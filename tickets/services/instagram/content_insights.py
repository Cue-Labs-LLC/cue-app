"""Organic Instagram content performance for the org's connected account.

Reads live from ``graph.instagram.com`` (Instagram API with Instagram Login) using the
same connection the DM agent uses — nothing is persisted. The last 12 months are pulled
as weekly time slices fetched in parallel, each one request with the posts' lifetime
insights inlined via field expansion — rather than one insights call per post. Measured
on a 272-post year: ~30s per-post (6 workers), ~7s with monthly slices (Meta's response
time grows with posts per request, so the busiest month dominated), ~4-5s weekly. That single 12-month pull is
cached per (account, token) and every window, sort, filter, and grouping is derived from
it, so switching ranges never hits Meta again; Refresh bypasses the cache. If a slice's
expanded request fails, that slice falls back to listing posts + per-post insights calls.

Insights need the ``instagram_business_manage_insights`` scope. An account connected
before that scope was requested still gets the post list + like/comment counts (both
come from the media node under ``instagram_business_basic``), and the page asks the
organizer to reconnect for the rest.

Organizers can define their own single-choice custom fields for posts (e.g. "Content
pillar": Lineup / BTS / Recap). Values are stored per media id
(``InstagramPostCustomFieldValue``) and attached to the rows on every request, so the
charts and breakdown can be split by a field's options (``compare``) or narrowed to one
value (``tag``) without touching the cached Graph pull.

Pattern: ``InstagramContentInsightsCalculator(org, window=..., sort=...).calculate()``.
"""

import hashlib
import logging
import statistics
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

from django.core.cache import cache as django_cache
from django.utils import timezone as django_tz

from .graph_client import InstagramGraphAPIError, InstagramGraphClient

logger = logging.getLogger(__name__)

WINDOW_CHOICES = [
    ('30d', 'Last 30 days', 30),
    ('90d', 'Last 90 days', 90),
    ('180d', 'Last 6 months', 180),
    ('365d', 'Last 12 months', 365),
]
DEFAULT_WINDOW = '90d'
# Every window is cut from one pull covering the longest window.
FETCH_DAYS = max(days for _key, _label, days in WINDOW_CHOICES)
# The pull is split into slices of this many days, all fetched concurrently: Meta pages
# /me/media sequentially and its response time grows with the posts per request, so
# many small slices beat a few large ones. 53 weekly slices cover the year in one wave.
SLICE_DAYS = 7
SLICE_WORKERS = 53
# Safety bound on posts per pull (~3 posts/day for a year). Hitting it is surfaced on
# the page, never silent.
MAX_POSTS = 1000
# Per-post insights calls, used only by the fallback path.
INSIGHTS_WORKERS = 8
TOP_POSTS = 4
# Instagram finalizes a post's numbers over ~48h, so an hour-old pull is still current.
CACHE_TTL_SECONDS = 60 * 60

# Lifetime metrics per product type. Requesting a metric the type doesn't support errors
# the whole call, so each type asks only for what Meta documents for it, falling back to
# CORE_METRICS if the richer set is rejected (e.g. a metric still "in development").
REEL_METRICS = (
    'reach', 'views', 'likes', 'comments', 'shares', 'saved', 'total_interactions',
    'ig_reels_avg_watch_time', 'reels_skip_rate',
)
FEED_METRICS = (
    'reach', 'views', 'likes', 'comments', 'shares', 'saved', 'total_interactions',
    'profile_visits', 'follows',
)
CORE_METRICS = ('reach', 'likes', 'comments', 'shares', 'saved', 'total_interactions')
# Requested together through field expansion: Meta returns only the metrics each post's
# type supports instead of erroring, so one request covers every format.
ALL_METRICS = tuple(dict.fromkeys(FEED_METRICS + REEL_METRICS))
# Metrics Meta labels "estimated and in development" (reels_skip_rate, added Dec 2025).
# If a request including them is rejected, it's retried without them before falling
# back further, so a flaky new metric costs only the hook rate, never the whole page.
OPTIONAL_METRICS = ('reels_skip_rate',)


def _without_optional(metrics):
    return tuple(m for m in metrics if m not in OPTIONAL_METRICS)

FORMAT_REEL = 'reel'
FORMAT_PHOTO = 'photo'
FORMAT_CAROUSEL = 'carousel'
FORMAT_LABELS = OrderedDict([
    (FORMAT_REEL, 'Reels'),
    (FORMAT_PHOTO, 'Photos'),
    (FORMAT_CAROUSEL, 'Carousels'),
])
FORMAT_SINGULAR = {FORMAT_REEL: 'Reel', FORMAT_PHOTO: 'Photo', FORMAT_CAROUSEL: 'Carousel'}

# Sort key -> (label, row field). All sorts are descending except "published".
SORTS = OrderedDict([
    ('published', ('Newest', 'published_at')),
    ('reach', ('Reach', 'reach')),
    ('views', ('Views', 'views')),
    ('engagement_rate', ('Engagement rate', 'engagement_rate')),
    ('interactions', ('Interactions', 'interactions')),
    ('comments', ('Comments', 'comments')),
    ('shares', ('Shares', 'shares')),
    ('saves', ('Saves', 'saves')),
    ('follows', ('Follows', 'follows')),
    ('hook_rate', ('Hook rate', 'hook_rate')),
])
DEFAULT_SORT = 'published'

# Chart grouping: one bar per post, or posts rolled up into calendar weeks / months.
GROUPS = OrderedDict([
    ('post', 'Post'),
    ('week', 'Week'),
    ('month', 'Month'),
])
DEFAULT_GROUP = 'post'

# "Compare by": the dimension the charts and breakdown tiles are split on. Either the
# post format or the id (as a string) of one of the org's Instagram-post custom fields.
COMPARE_FORMAT = 'format'
# Custom-field options are coloured from a fixed categorical palette (CSS variables
# ``--opt-0`` .. ``--opt-7`` on the page), assigned by option order; posts without a
# value share the neutral ``--opt-none``.
OPTION_COLOR_SLOTS = 8
UNTAGGED_KEY = 'none'
UNTAGGED_LABEL = 'Untagged'

# The detail panel's "How it compares" needs this many peer posts in a group before it
# shows a typical value for it — below that, one post decides the median.
MIN_POSTS_TO_COMPARE = 3

# Trailing window (days) for the posting-frequency chart's average line.
ROLLING_DAYS = 7

# Insight status per post.
INSIGHTS_OK = 'ok'
INSIGHTS_PERMISSION = 'permission'
INSIGHTS_UNAVAILABLE = 'unavailable'


def resolve_window(key):
    """``(key, label, days)`` for a window key, falling back to the default."""
    for choice in WINDOW_CHOICES:
        if choice[0] == key:
            return choice
    return next(c for c in WINDOW_CHOICES if c[0] == DEFAULT_WINDOW)


def classify_format(media):
    """Map a media node onto Reels / Photos / Carousels.

    ``media_product_type`` is the precise signal, but it isn't always returned under
    Instagram Login, so fall back to ``media_type``: every video published to the feed
    since 2022 is a reel.
    """
    product = (media.get('media_product_type') or '').upper()
    media_type = (media.get('media_type') or '').upper()
    if product == 'REELS' or media_type == 'VIDEO':
        return FORMAT_REEL
    if media_type == 'CAROUSEL_ALBUM':
        return FORMAT_CAROUSEL
    return FORMAT_PHOTO


def _parse_timestamp(raw):
    # Meta sends e.g. "2026-11-02T18:04:11+0000" (no colon in the offset).
    if not raw:
        return None
    try:
        return datetime.strptime(raw, '%Y-%m-%dT%H:%M:%S%z')
    except ValueError:
        try:
            return datetime.fromisoformat(raw)
        except ValueError:
            return None


def _rate(numerator, denominator):
    if not denominator or numerator is None:
        return None
    return round(numerator / denominator * 100, 1)


def hook_rate_from_skip_rate(skip_rate):
    """Hook rate (% of a reel's initial views that got past the first 3 seconds).

    Meta's ``reels_skip_rate`` is the share of initial views skipped within 3 seconds.
    It's documented as a percentage but Meta publishes no sample value, so a float in
    (0, 1] is read as a fraction. A real skip rate under 1% is implausible, so the two
    can't be confused in practice.
    """
    if not isinstance(skip_rate, (int, float)) or isinstance(skip_rate, bool):
        return None
    pct = skip_rate * 100 if isinstance(skip_rate, float) and 0 < skip_rate <= 1 else skip_rate
    return round(100 - min(max(pct, 0), 100), 1)


def _weighted_hook_rate(posts):
    """View-weighted hook rate across reels, so a 50-view reel doesn't count as much as
    a 50,000-view one. Reels without a view count fall back to an even weight."""
    hooked = [p for p in posts if p.get('hook_rate') is not None]
    if not hooked:
        return None
    if all(p.get('views') for p in hooked):
        total_views = sum(p['views'] for p in hooked)
        return round(sum(p['hook_rate'] * p['views'] for p in hooked) / total_views, 1)
    return round(sum(p['hook_rate'] for p in hooked) / len(hooked), 1)


def _avg(values):
    values = [v for v in values if v is not None]
    if not values:
        return None
    return round(sum(values) / len(values))


def _sum(values):
    values = [v for v in values if v is not None]
    return sum(values) if values else None


class InstagramContentInsightsCalculator:
    """Per-post and per-format organic metrics for one org's Instagram account."""

    def __init__(self, organization, window=None, sort=None, fmt=None, group=None,
                 compare=None, tag=None, client=None):
        self.organization = organization
        self.window, self.window_label, self.window_days = resolve_window(window)
        self.sort = sort if sort in SORTS else DEFAULT_SORT
        self.format_filter = fmt if fmt in FORMAT_LABELS else ''
        self.group = group if group in GROUPS else DEFAULT_GROUP
        self._compare_raw = str(compare or '')
        self._tag_raw = str(tag or '')
        self._client = client
        self._post_fields = None

    # -- custom fields -----------------------------------------------------------

    @property
    def post_fields(self):
        """The org's Instagram-post custom fields (options prefetched), in display order."""
        if self._post_fields is None:
            from ...models import CustomField
            self._post_fields = list(
                CustomField.objects
                .filter(organization=self.organization,
                        applies_to=CustomField.APPLIES_TO_INSTAGRAM_POST)
                .prefetch_related('options')
            )
        return self._post_fields

    def _field(self, field_id):
        return next((f for f in self.post_fields if str(f.pk) == str(field_id)), None)

    @property
    def compare_field(self):
        """The custom field the charts are split by, or ``None`` for format."""
        if not self._compare_raw or self._compare_raw == COMPARE_FORMAT:
            return None
        return self._field(self._compare_raw)

    @property
    def compare(self):
        field = self.compare_field
        return str(field.pk) if field else COMPARE_FORMAT

    @property
    def compare_label(self):
        field = self.compare_field
        return field.name if field else 'Format'

    @property
    def tag_filter(self):
        """``{'key', 'field', 'option', 'label'}`` for the active value filter, or ``None``.

        ``tag`` is an option id (posts with that value) or ``none-<field id>`` (posts
        with no value for that field). Anything else is ignored.
        """
        raw = self._tag_raw
        if not raw:
            return None
        if raw.startswith(f'{UNTAGGED_KEY}-'):
            field = self._field(raw[len(UNTAGGED_KEY) + 1:])
            if field is None:
                return None
            return {
                'key': f'{UNTAGGED_KEY}-{field.pk}', 'field': field, 'option': None,
                'label': f'{field.name}: {UNTAGGED_LABEL}',
            }
        for field in self.post_fields:
            for option in field.options.all():
                if str(option.pk) == raw:
                    return {
                        'key': str(option.pk), 'field': field, 'option': option,
                        'label': f'{field.name}: {option.label}',
                    }
        return None

    @property
    def tag(self):
        active = self.tag_filter
        return active['key'] if active else ''

    @staticmethod
    def option_color_var(index):
        return f'--opt-{index % OPTION_COLOR_SLOTS}'

    def _option_colors(self):
        return {
            option.pk: self.option_color_var(i)
            for field in self.post_fields
            for i, option in enumerate(field.options.all())
        }

    def _attach_fields(self, posts):
        """Add each post's custom field values (one query for all posts).

        ``fields`` maps field id -> option; ``field_values`` is the display list in
        field order.
        """
        from ...models import InstagramPostCustomFieldValue

        fields = self.post_fields
        values = {}
        if fields and posts:
            options = {o.pk: o for f in fields for o in f.options.all()}
            rows = (InstagramPostCustomFieldValue.objects
                    .filter(organization=self.organization,
                            custom_field__in=[f.pk for f in fields],
                            ig_media_id__in=[p['id'] for p in posts])
                    .values_list('ig_media_id', 'custom_field_id', 'custom_field_option_id'))
            for media_id, field_id, option_id in rows:
                option = options.get(option_id)
                if option is not None and option.custom_field_id == field_id:
                    values.setdefault(media_id, {})[field_id] = option
        colors = self._option_colors() if values else {}
        for post in posts:
            post['fields'] = values.get(post['id'], {})
            post['field_values'] = [
                {
                    'field_id': f.pk,
                    'field': f.name,
                    'option_id': post['fields'][f.pk].pk,
                    'label': post['fields'][f.pk].label,
                    'color_var': colors.get(post['fields'][f.pk].pk, '--opt-none'),
                }
                for f in fields if f.pk in post['fields']
            ]

    def _matches_tag(self, post):
        active = self.tag_filter
        if active is None:
            return True
        current = post['fields'].get(active['field'].pk)
        if active['option'] is None:
            return current is None
        return current is not None and current.pk == active['option'].pk

    def _groups(self):
        """The groups the charts and breakdown are split into for the active compare
        dimension: ``([{'key', 'label', 'color_var', ...}], key_of)``."""
        field = self.compare_field
        if field is None:
            groups = [
                {'key': fmt, 'format': fmt, 'label': label, 'color_var': f'--fmt-{fmt}'}
                for fmt, label in FORMAT_LABELS.items()
            ]
            return groups, lambda post: post['format']
        groups = [
            {'key': str(option.pk), 'label': option.label,
             'color_var': self.option_color_var(i), 'tag': str(option.pk)}
            for i, option in enumerate(field.options.all())
        ]
        groups.append({
            'key': UNTAGGED_KEY, 'label': UNTAGGED_LABEL, 'color_var': '--opt-none',
            'tag': f'{UNTAGGED_KEY}-{field.pk}', 'untagged': True,
        })

        def key_of(post):
            option = post['fields'].get(field.pk)
            return str(option.pk) if option is not None else UNTAGGED_KEY

        return groups, key_of

    @property
    def client(self):
        if self._client is None:
            self._client = InstagramGraphClient(self.organization.instagram_page_access_token)
        return self._client

    @property
    def sort_label(self):
        return SORTS[self.sort][0]

    # -- public --------------------------------------------------------------

    def calculate(self, refresh=False):
        """Build the page payload. Raises ``InstagramGraphAPIError`` if the account
        or media list can't be read (per-post insight failures degrade gracefully)."""
        raw = self._raw(refresh=refresh)
        cutoff = raw['fetched_at'] - timedelta(days=self.window_days)
        in_window = [item for item in raw['posts'] if item['published_at'] >= cutoff]
        # A capped pull only cuts this window short if a dropped post falls inside it.
        dropped = raw['newest_dropped_at']
        truncated = dropped is not None and dropped >= cutoff
        posts = [self._build_row(item, raw['followers']) for item in in_window]
        self._attach_events(posts)
        self._attach_fields(posts)
        posts_with_insights = [p for p in posts if p['has_insights']]

        median_reach = None
        reaches = [p['reach'] for p in posts_with_insights if p['reach'] is not None]
        if reaches:
            median_reach = statistics.median(reaches)
        for post in posts:
            post['reach_index'] = (
                round(post['reach'] / median_reach, 1)
                if median_reach and post['reach'] is not None else None
            )

        visible = [
            p for p in posts
            if (not self.format_filter or p['format'] == self.format_filter)
            and self._matches_tag(p)
        ]
        # The weekly roll-up feeds the always-visible weekly table; the chart reuses it
        # (or a monthly one) when grouped.
        weeks = self._periods(visible, raw['fetched_at'], 'week')
        if self.group == 'week':
            periods = weeks
        elif self.group == 'month':
            periods = self._periods(visible, raw['fetched_at'], 'month')
        else:
            periods = []
        # A "top posts" strip only means something with enough posts to rank.
        ranked = [p for p in visible if p['has_insights'] and p['reach'] is not None]
        top_posts = (
            sorted(ranked, key=lambda p: p['reach'], reverse=True)[:TOP_POSTS]
            if len(ranked) > TOP_POSTS else []
        )
        return {
            'account': raw['account'],
            'followers': raw['followers'],
            'fetched_at': raw['fetched_at'],
            'insights_permission_missing': any(
                p['insights_status'] == INSIGHTS_PERMISSION for p in posts
            ),
            'unavailable_count': sum(
                1 for p in posts if p['insights_status'] == INSIGHTS_UNAVAILABLE
            ),
            'truncated': truncated,
            'max_posts': MAX_POSTS,
            'post_count': len(posts),
            'totals': self._totals(posts, posts_with_insights, median_reach, raw['followers']),
            # Per-group tiles for the compare dimension (format or a custom field).
            # Comparing by format covers every post, like the KPIs; comparing by a
            # field follows the format filter, so "Recaps vs BTS among reels" works.
            'formats': (
                self._breakdown(posts_with_insights, posts)
                if self.compare_field is None else
                self._breakdown(
                    [p for p in posts_with_insights
                     if not self.format_filter or p['format'] == self.format_filter],
                    [p for p in posts
                     if not self.format_filter or p['format'] == self.format_filter],
                )
            ),
            'compare': {'key': self.compare, 'label': self.compare_label},
            'post_fields': self.post_fields,
            'active_tag': self.tag_filter,
            'posts': self._sorted(visible),
            'top_posts': top_posts,
            # The chart follows the format filter (like the posts table); its dashed
            # baseline stays the all-posts median so "beats your typical post" means the
            # same thing on every filter, matching the table's "vs median" column.
            'chart': (
                self._chart([p for p in visible if p['has_insights']], median_reach)
                if self.group == 'post' else self._period_chart(periods)
            ),
            'periods': periods,
            'weeks': weeks,
            # Posting frequency: needs only publish dates, so it renders even without
            # the insights scope. Follows the format filter like the reach chart.
            'cadence': self._cadence(visible, raw['fetched_at']),
        }

    def post_detail(self, media_id):
        """Everything the detail panel shows for one post, or ``None`` if it isn't in
        the current window's pull.

        Benchmarks compare the post with the window's medians across all posts and the
        same format, so "1,200 reach" reads as good or bad at a glance. Carousel slides are fetched on demand (one call, cached an hour).
        """
        data = self.calculate()
        post = next((p for p in data['posts'] if p['id'] == media_id), None)
        if post is None:
            return None
        measured = [p for p in data['posts'] if p['has_insights'] and p['reach'] is not None]

        def benchmark(label, peers):
            peers = [p for p in peers if p['id'] != media_id]
            if len(peers) < MIN_POSTS_TO_COMPARE:
                return None
            reach = statistics.median(p['reach'] for p in peers)
            rates = [p['engagement_rate'] for p in peers if p['engagement_rate'] is not None]
            return {
                'label': label,
                'peers': len(peers),
                'median_reach': round(reach),
                'reach_ratio': round(post['reach'] / reach, 1) if reach and post['reach'] is not None else None,
                'median_engagement_rate': round(statistics.median(rates), 1) if rates else None,
            }

        candidates = [
            benchmark('All posts', measured),
            benchmark(f"{FORMAT_LABELS[post['format']]}", [p for p in measured if p['format'] == post['format']]),
        ]
        # One more row per custom field value on the post ("Recap" posts).
        for value in post['field_values']:
            candidates.append(benchmark(value['label'], [
                p for p in measured
                if p['fields'].get(value['field_id']) is not None
                and p['fields'][value['field_id']].pk == value['option_id']
            ]))
        benchmarks = [b for b in candidates if b]

        # Hook rate is reels-only, so it's compared with the other reels' median.
        peer_hooks = [
            p['hook_rate'] for p in data['posts']
            if p['id'] != media_id and p['format'] == FORMAT_REEL and p['hook_rate'] is not None
        ]
        typical_hook_rate = (
            round(statistics.median(peer_hooks), 1)
            if len(peer_hooks) >= MIN_POSTS_TO_COMPARE else None
        )

        return {
            'post': post,
            'benchmarks': benchmarks,
            'typical_hook_rate': typical_hook_rate,
            'slides': self._carousel_slides(post) if post['format'] == FORMAT_CAROUSEL else [],
            'followers': data['followers'],
            'window_label': self.window_label,
            # One select per custom field in the panel, current value preselected.
            'field_choices': [
                {
                    'field': field,
                    'current': post['fields'][field.pk].pk if field.pk in post['fields'] else None,
                    'options': [
                        {'id': option.pk, 'label': option.label,
                         'color_var': self.option_color_var(i)}
                        for i, option in enumerate(field.options.all())
                    ],
                }
                for field in self.post_fields
            ],
        }

    def _carousel_slides(self, post):
        key = f"ig_carousel:{self.organization.pk}:{post['id']}"
        slides = django_cache.get(key)
        if slides is None:
            try:
                children = self.client.get_media_children(post['id'])
            except InstagramGraphAPIError as exc:
                logger.info("Instagram carousel slides unavailable for %s: %s", post['id'], exc)
                return []
            slides = [
                {
                    'is_video': (child.get('media_type') or '').upper() == 'VIDEO',
                    'media_url': child.get('media_url') or '',
                    'thumbnail_url': child.get('thumbnail_url') or '',
                }
                for child in children
            ]
            django_cache.set(key, slides, CACHE_TTL_SECONDS)
        return slides

    def rows_for_media_ids(self, media_ids):
        """Fully built post rows (metrics, reach index, labels, events) for ``media_ids``.

        Posts in the cached 12-month pull are free; older ones are fetched one by one
        (cached an hour). Reach index is against the 12-month median. Ids Instagram no
        longer returns (deleted posts) are skipped and reported in ``missing``.
        """
        raw = self._raw()
        followers = raw['followers']
        by_id = {item['id']: item for item in raw['posts']}
        items, missing = [], []
        for media_id in media_ids:
            item = by_id.get(media_id) or self._fetch_single(media_id)
            if item is None:
                missing.append(media_id)
            else:
                items.append(item)
        rows = [self._build_row(item, followers) for item in items]
        self._attach_events(rows)
        self._attach_fields(rows)
        reaches = [
            item['insights']['reach'] for item in raw['posts']
            if item.get('insights_status') == INSIGHTS_OK
            and isinstance((item.get('insights') or {}).get('reach'), (int, float))
        ]
        median_reach = statistics.median(reaches) if reaches else None
        for row in rows:
            row['reach_index'] = (
                round(row['reach'] / median_reach, 1)
                if median_reach and row['reach'] is not None else None
            )
        return rows, missing

    def _fetch_single(self, media_id):
        key = f"ig_media:{self.organization.pk}:{media_id}"
        cached = django_cache.get(key)
        if cached is not None:
            return cached or None
        item, error = None, None
        for metrics in (ALL_METRICS, _without_optional(ALL_METRICS)):
            try:
                item = self.client.get_media_with_insights(media_id, metrics)
                break
            except InstagramGraphAPIError as exc:
                if exc.is_token_error or exc.is_rate_limited:
                    raise
                error = exc
                # Only a rejected metric is worth retrying with fewer; a deleted post
                # ("Object does not exist") would fail the same way again.
                if 'metric' not in str(exc).lower():
                    break
        if item is None:
            logger.info("Instagram media %s unavailable: %s", media_id, error)
            django_cache.set(key, {}, CACHE_TTL_SECONDS)
            return None
        prepared = self._prepare([item])
        if not prepared:
            return None
        prepared = prepared[0]
        metrics = prepared.get('insights')
        prepared['insights_status'] = INSIGHTS_OK if metrics else INSIGHTS_UNAVAILABLE
        prepared['insights'] = metrics or {}
        django_cache.set(key, prepared, CACHE_TTL_SECONDS)
        return prepared

    def raw_posts(self, refresh=False):
        """The cached 12-month pull's post dicts (newest first), for background jobs."""
        return self._raw(refresh=refresh)['posts']

    # -- linked events ---------------------------------------------------------

    def _attach_events(self, posts):
        """Add the events each post is linked to (one query for all posts)."""
        from ...models import InstagramPostEvent

        events = {}
        for link in (InstagramPostEvent.objects
                     .filter(organization=self.organization,
                             ig_media_id__in=[p['id'] for p in posts],
                             event__deleted_at__isnull=True)
                     .select_related('event').order_by('event__start_date')):
            events.setdefault(link.ig_media_id, []).append(link.event)
        for post in posts:
            post['events'] = events.get(post['id'], [])

    # -- fetching ------------------------------------------------------------

    def _cache_key(self):
        # One pull per account serves every window. Keyed on a token fingerprint so
        # reconnecting (new token, possibly new scopes) never serves an old pull.
        token = self.organization.instagram_page_access_token or ''
        fingerprint = hashlib.sha256(token.encode()).hexdigest()[:12]
        return (
            f'ig_content:v3:{self.organization.pk}:'
            f'{self.organization.instagram_business_account_id}:{fingerprint}'
        )

    def _raw(self, refresh=False):
        key = self._cache_key()
        if not refresh:
            cached = django_cache.get(key)
            if cached is not None:
                return cached
        raw = self._fetch()
        django_cache.set(key, raw, CACHE_TTL_SECONDS)
        return raw

    def _fetch(self):
        account = self.client.get_account_profile()
        now = django_tz.now()
        since = now - timedelta(days=FETCH_DAYS)
        slices = []
        start = since
        while start < now:
            end = min(start + timedelta(days=SLICE_DAYS), now)
            slices.append((start, end))
            start = end

        # Errors that make the whole pull meaningless (expired token, rate limit)
        # propagate out of pool.map; anything else is handled per slice.
        with ThreadPoolExecutor(max_workers=SLICE_WORKERS) as pool:
            slice_results = list(pool.map(lambda sl: self._fetch_slice(*sl), slices))

        posts, seen = [], set()
        for items in slice_results:
            for item in items:
                # since/until are inclusive, so a post exactly on a boundary can come
                # back in two slices.
                if item['id'] in seen or item['published_at'] < since:
                    continue
                seen.add(item['id'])
                posts.append(item)
        posts.sort(key=lambda p: p['published_at'], reverse=True)
        newest_dropped_at = posts[MAX_POSTS]['published_at'] if len(posts) > MAX_POSTS else None
        posts = posts[:MAX_POSTS]

        followers = account.get('followers_count')
        return {
            'account': {
                'username': account.get('username') or self.organization.instagram_username,
                'profile_picture_url': account.get('profile_picture_url') or '',
                'media_count': account.get('media_count'),
            },
            'followers': followers if isinstance(followers, int) else None,
            'posts': posts,
            'newest_dropped_at': newest_dropped_at,
            'fetched_at': now,
        }

    def _fetch_slice(self, since, until):
        """Posts published in [since, until] with their insights attached."""
        fallback_reason = None
        for metric_set in (ALL_METRICS, _without_optional(ALL_METRICS)):
            try:
                media = self.client.list_media_with_insights(
                    metrics=metric_set, since=since, until=until, max_items=MAX_POSTS + 1,
                )
            except InstagramGraphAPIError as exc:
                if exc.is_token_error or exc.is_rate_limited:
                    raise
                fallback_reason = exc
                if exc.is_permission_error:
                    break
                continue
            items = self._prepare(media)
            for item in items:
                metrics = item.get('insights')
                item['insights_status'] = INSIGHTS_OK if metrics else INSIGHTS_UNAVAILABLE
                item['insights'] = metrics or {}
            return items

        items = self._prepare(
            self.client.list_media(since=since, until=until, max_items=MAX_POSTS + 1)
        )
        if fallback_reason.is_permission_error:
            # No insights scope: per-post calls would fail the same way, so don't make
            # them. Likes/comments still come from the media node.
            for item in items:
                item['insights_status'] = INSIGHTS_PERMISSION
                item['insights'] = {}
            return items

        logger.info(
            "Instagram expanded insights failed for %s..%s (%s); falling back to per-post",
            since.date(), until.date(), fallback_reason,
        )
        with ThreadPoolExecutor(max_workers=INSIGHTS_WORKERS) as pool:
            results = list(pool.map(self._fetch_insights, items))
        for item, (status, metrics) in zip(items, results):
            item['insights_status'] = status
            item['insights'] = metrics
        return items

    @staticmethod
    def _prepare(media):
        """Parse timestamps + formats; drop items without a usable timestamp."""
        items = []
        for item in media:
            published_at = _parse_timestamp(item.get('timestamp'))
            if published_at is None:
                continue
            items.append(dict(item, published_at=published_at, format=classify_format(item)))
        return items

    def _fetch_insights(self, item):
        """``(status, metrics)`` for one post; never raises."""
        preferred = REEL_METRICS if item['format'] == FORMAT_REEL else FEED_METRICS
        attempts = list(dict.fromkeys((preferred, _without_optional(preferred), CORE_METRICS)))
        for metrics in attempts:
            try:
                return INSIGHTS_OK, self.client.get_media_insights(item['id'], metrics)
            except InstagramGraphAPIError as exc:
                if exc.is_permission_error or exc.is_token_error:
                    return INSIGHTS_PERMISSION, {}
                if exc.is_rate_limited:
                    break
                # Unsupported metric for this media, or a post Meta has no insights
                # for (e.g. published before the account went professional): try the
                # smaller sets once each, then give up on this post only.
                continue
        logger.info("Instagram insights unavailable for media %s", item.get('id'))
        return INSIGHTS_UNAVAILABLE, {}

    # -- shaping -------------------------------------------------------------

    def _build_row(self, item, followers):
        metrics = item.get('insights') or {}
        has_insights = item.get('insights_status') == INSIGHTS_OK and bool(metrics)
        # Likes/comments fall back to the media node's own counters, which don't need
        # the insights scope.
        likes = metrics.get('likes', item.get('like_count'))
        comments = metrics.get('comments', item.get('comments_count'))
        reach = metrics.get('reach')
        shares = metrics.get('shares')
        saves = metrics.get('saved')
        interactions = metrics.get('total_interactions')
        if interactions is None and has_insights:
            interactions = _sum([likes, comments, shares, saves])
        watch_ms = metrics.get('ig_reels_avg_watch_time')
        fmt = item['format']
        caption = (item.get('caption') or '').strip()
        thumbnail = item.get('thumbnail_url') or (
            item.get('media_url') if fmt != FORMAT_REEL else ''
        )
        return {
            'id': item.get('id'),
            'permalink': item.get('permalink') or '',
            'thumbnail': thumbnail or '',
            # Full-size media for the detail panel: a photo, a carousel's first slide,
            # or a reel's mp4 (Meta omits it for reels with copyrighted audio).
            'media_url': item.get('media_url') or '',
            'media_type': (item.get('media_type') or '').upper(),
            'caption': caption,
            'published_at': item['published_at'],
            'format': fmt,
            'format_label': FORMAT_SINGULAR[fmt],
            'has_insights': has_insights,
            'insights_status': item.get('insights_status'),
            'reach': reach,
            'views': metrics.get('views'),
            'likes': likes,
            'comments': comments,
            'shares': shares,
            'saves': saves,
            'interactions': interactions,
            'follows': metrics.get('follows'),
            'profile_visits': metrics.get('profile_visits'),
            'avg_watch_seconds': round(watch_ms / 1000, 1) if watch_ms else None,
            'hook_rate': hook_rate_from_skip_rate(metrics.get('reels_skip_rate')),
            'engagement_rate': _rate(interactions, reach),
            'reach_rate': _rate(reach, followers),
        }

    def _totals(self, posts, measured, median_reach, followers):
        reach = _sum(p['reach'] for p in measured)
        interactions = _sum(p['interactions'] for p in measured)
        shares = _sum(p['shares'] for p in measured)
        saves = _sum(p['saves'] for p in measured)
        feed_posts = [p for p in measured if p['format'] != FORMAT_REEL]
        follows = _sum(p['follows'] for p in feed_posts)
        avg_reach = _avg(p['reach'] for p in measured)
        measured_reels = [p for p in measured if p['format'] == FORMAT_REEL]
        return {
            'posts': len(posts),
            'measured_posts': len(measured),
            'reels': sum(1 for p in posts if p['format'] == FORMAT_REEL),
            'posts_per_week': round(len(posts) / (self.window_days / 7), 1),
            'reach': reach,
            'avg_reach': avg_reach,
            'median_reach': round(median_reach) if median_reach is not None else None,
            'reach_rate': _rate(avg_reach, followers),
            # Reach-weighted: total interactions over total reach, so one viral post
            # isn't drowned out by (or doesn't drown out) a dozen small ones.
            'engagement_rate': _rate(interactions, reach),
            'interactions': interactions,
            'shares': shares,
            'saves': saves,
            'saves_shares': _sum([shares, saves]),
            'follows': follows,
            'follows_measured': any(p['follows'] is not None for p in feed_posts),
            'hook_rate': _weighted_hook_rate(measured_reels),
            'hook_rate_reels': sum(1 for p in measured_reels if p['hook_rate'] is not None),
            'likes': _sum(p['likes'] for p in posts),
            'comments': _sum(p['comments'] for p in posts),
        }

    def _breakdown(self, measured, posts):
        """One row per compare group (format, or a custom field's options + Untagged)
        that has posts."""
        groups, key_of = self._groups()
        rows = []
        for group in groups:
            fmt_all = [p for p in posts if key_of(p) == group['key']]
            if not fmt_all:
                continue
            fmt_measured = [p for p in measured if key_of(p) == group['key']]
            reach = _sum(p['reach'] for p in fmt_measured)
            interactions = _sum(p['interactions'] for p in fmt_measured)
            rows.append({
                **group,
                'posts': len(fmt_all),
                'share_of_posts': _rate(len(fmt_all), len(posts)),
                'avg_reach': _avg(p['reach'] for p in fmt_measured),
                'avg_views': _avg(p['views'] for p in fmt_measured),
                'engagement_rate': _rate(interactions, reach),
                'avg_shares': _avg(p['shares'] for p in fmt_measured),
                'avg_saves': _avg(p['saves'] for p in fmt_measured),
                'avg_likes': _avg(p['likes'] for p in fmt_all),
                'avg_comments': _avg(p['comments'] for p in fmt_all),
            })
        # Flag the leader on each comparative metric, only when there's a choice.
        if len([r for r in rows if r['avg_reach'] is not None]) > 1:
            for metric in ('avg_reach', 'engagement_rate'):
                best = max(
                    (r for r in rows if r[metric] is not None),
                    key=lambda r: r[metric], default=None,
                )
                if best is not None:
                    best[f'best_{metric}'] = True
        return rows

    def _sorted(self, posts):
        if self.sort == 'published':
            return sorted(posts, key=lambda p: p['published_at'], reverse=True)
        field = SORTS[self.sort][1]
        # Posts without the metric sink to the bottom, newest first among themselves.
        with_value = [p for p in posts if p[field] is not None]
        without = [p for p in posts if p[field] is None]
        with_value.sort(key=lambda p: (p[field], p['published_at']), reverse=True)
        without.sort(key=lambda p: p['published_at'], reverse=True)
        return with_value + without

    # -- weekly / monthly roll-up ------------------------------------------------

    @staticmethod
    def _period_start(day, group):
        """First day of the week (Monday) or month containing ``day``."""
        if group == 'week':
            return day - timedelta(days=day.weekday())
        return day.replace(day=1)

    @staticmethod
    def _next_period(start, group):
        if group == 'week':
            return start + timedelta(days=7)
        return (start.replace(day=28) + timedelta(days=4)).replace(day=1)

    def _periods(self, posts, until, group):
        """Posts rolled up into consecutive weeks/months across the whole window.

        Every period in the window is present, including ones with no posts, so a gap in
        publishing shows up as a gap rather than being silently skipped. Reach and
        interactions sum the posts' own lifetime numbers (not de-duplicated across
        posts), so totals reflect both how often you posted and how well it landed;
        ``avg_reach`` and ``engagement_rate`` are the per-post quality read. Likes and
        comments come from every post (they don't need the insights scope).
        """
        tz = django_tz.get_current_timezone()
        local_until = until.astimezone(tz).date()
        first_day = local_until - timedelta(days=self.window_days)
        groups, key_of = self._groups()
        buckets = OrderedDict()
        start = self._period_start(first_day, group)
        last = self._period_start(local_until, group)
        while start <= last:
            buckets[start] = []
            start = self._next_period(start, group)
        for post in posts:
            key = self._period_start(post['published_at'].astimezone(tz).date(), group)
            if key in buckets:
                buckets[key].append(post)

        periods = []
        for start, members in buckets.items():
            measured = [p for p in members if p['has_insights'] and p['reach'] is not None]
            reach = _sum(p['reach'] for p in measured)
            interactions = _sum(p['interactions'] for p in measured)
            end = self._next_period(start, group) - timedelta(days=1)
            if group == 'week':
                label = start.strftime('%b %-d')
                title = f"Week of {start.strftime('%b %-d, %Y')}"
            else:
                label = start.strftime("%b '%y")
                title = start.strftime('%B %Y')
            periods.append({
                'start': start,
                'end': end,
                'label': label,
                'title': title,
                # The first/last period can be cut off by the window edges.
                'partial': start < first_day or end > local_until,
                'posts': len(members),
                'measured_posts': len(measured),
                'posts_by_format': {
                    fmt: sum(1 for p in members if p['format'] == fmt) for fmt in FORMAT_LABELS
                },
                'reach_by_format': {
                    fmt: _sum(p['reach'] for p in measured if p['format'] == fmt)
                    for fmt in FORMAT_LABELS
                },
                # The same split for the active compare dimension (format or a field).
                'posts_by_group': [
                    {**g, 'posts': sum(1 for p in members if key_of(p) == g['key'])}
                    for g in groups
                ],
                'reach_by_group': {
                    g['key']: _sum(p['reach'] for p in measured if key_of(p) == g['key'])
                    for g in groups
                },
                'reach': reach,
                'avg_reach': _avg(p['reach'] for p in measured),
                'views': _sum(p['views'] for p in measured),
                'likes': _sum(p['likes'] for p in members),
                'comments': _sum(p['comments'] for p in members),
                'interactions': interactions,
                'engagement_rate': _rate(interactions, reach),
                'shares': _sum(p['shares'] for p in measured),
                'saves': _sum(p['saves'] for p in measured),
                'follows': _sum(p['follows'] for p in measured),
            })
        return periods

    def _cadence(self, posts, until):
        """Posts published per local calendar day across the window, split by the compare
        dimension (format by default).

        Every day is present (empty ones as zero) so gaps in posting are visible. Days
        run from the window's cutoff date to today, matching the posts the window keeps.
        ``rolling_avg`` is the trailing 7-day mean (posts/day), ``None`` until a full
        7 days are in the window.
        """
        tz = django_tz.get_current_timezone()
        last_day = until.astimezone(tz).date()
        first_day = last_day - timedelta(days=self.window_days)
        days = [first_day + timedelta(days=i) for i in range((last_day - first_day).days + 1)]
        index = {day: i for i, day in enumerate(days)}

        groups, key_of = self._groups()
        counts = {g['key']: [0] * len(days) for g in groups}
        for post in posts:
            i = index.get(post['published_at'].astimezone(tz).date())
            if i is not None:
                counts[key_of(post)][i] += 1
        totals = [sum(counts[g['key']][i] for g in groups) for i in range(len(days))]

        rolling = []
        for i in range(len(days)):
            if i < ROLLING_DAYS - 1:
                rolling.append(None)
            else:
                rolling.append(round(sum(totals[i - ROLLING_DAYS + 1:i + 1]) / ROLLING_DAYS, 2))

        longest_gap = run = 0
        for total in totals:
            run = 0 if total else run + 1
            longest_gap = max(longest_gap, run)
        posted = [i for i, total in enumerate(totals) if total]

        return {
            'labels': [day.strftime('%b %-d') for day in days],
            'titles': [day.strftime('%a, %b %-d, %Y') for day in days],
            'series': [
                # Zero days as null so stacked bars and tooltips skip them.
                {**g, 'data': [c or None for c in counts[g['key']]]}
                for g in groups if any(counts[g['key']])
            ],
            'totals': totals,
            'rolling_avg': rolling,
            'rolling_days': ROLLING_DAYS,
            'days': len(days),
            'days_posted': len(posted),
            'longest_gap': longest_gap,
            'busiest_day_posts': max(totals) if totals else 0,
            'days_since_last_post': (len(days) - 1 - posted[-1]) if posted else None,
        }

    def _period_chart(self, periods):
        """Summed reach per week/month, stacked by the compare dimension."""
        groups, _key_of = self._groups()
        series = []
        for group in groups:
            data = [p['reach_by_group'][group['key']] for p in periods]
            if any(v is not None for v in data):
                series.append({**group, 'data': data})
        return {
            'group': self.group,
            'labels': [p['label'] for p in periods] if series else [],
            'meta': [
                {
                    'title': p['title'] + (' (partial)' if p['partial'] else ''),
                    'posts': p['posts'],
                    'avg_reach': p['avg_reach'],
                    'engagement_rate': p['engagement_rate'],
                }
                for p in periods
            ],
            'series': series,
            'median_reach': None,
        }

    def _chart(self, measured, median_reach):
        """Reach per post in publish order, one dataset per compare group (for colour)."""
        ordered = sorted(
            (p for p in measured if p['reach'] is not None),
            key=lambda p: p['published_at'],
        )
        tz = django_tz.get_current_timezone()
        groups, key_of = self._groups()
        group_labels = {g['key']: g['label'] for g in groups}
        labels, meta = [], []
        series = {g['key']: [] for g in groups}
        for post in ordered:
            local = post['published_at'].astimezone(tz)
            labels.append(local.strftime('%b %-d'))
            meta.append({
                'date': local.strftime('%a, %b %-d, %Y'),
                'format': post['format_label'],
                'caption': post['caption'][:80],
                'engagement_rate': post['engagement_rate'],
                'views': post['views'],
                'hook_rate': post['hook_rate'],
                # The post's value for the compared field, shown in the tooltip.
                'group': group_labels[key_of(post)] if self.compare_field else None,
            })
            for key in series:
                series[key].append(post['reach'] if key_of(post) == key else None)
        return {
            'group': 'post',
            'labels': labels,
            'meta': meta,
            'series': [
                {**g, 'data': series[g['key']]}
                for g in groups if any(v is not None for v in series[g['key']])
            ],
            'median_reach': round(median_reach) if median_reach is not None else None,
        }
