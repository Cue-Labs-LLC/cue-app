from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('tickets', '0226_ads_analyst_org_role'),
    ]

    operations = [
        migrations.AlterField(
            model_name='organizationinvitation',
            name='org_role',
            field=models.CharField(choices=[('owner', 'Owner'), ('admin', 'Admin'), ('host', 'Host'), ('doorman', 'Doorman'), ('ads_analyst', 'Ads Analyst'), ('social_creator', 'Social Content Creator')], default='host', max_length=20),
        ),
        migrations.AlterField(
            model_name='organizationmembership',
            name='org_role',
            field=models.CharField(blank=True, choices=[('owner', 'Owner'), ('admin', 'Admin'), ('host', 'Host'), ('doorman', 'Doorman'), ('ads_analyst', 'Ads Analyst'), ('social_creator', 'Social Content Creator')], db_index=True, max_length=20, null=True),
        ),
        migrations.AlterField(
            model_name='userprofile',
            name='org_role',
            field=models.CharField(blank=True, choices=[('owner', 'Owner'), ('admin', 'Admin'), ('host', 'Host'), ('doorman', 'Doorman'), ('ads_analyst', 'Ads Analyst'), ('social_creator', 'Social Content Creator')], db_index=True, max_length=20, null=True),
        ),
    ]
