# Generated manually: convert tutor_user ForeignKey to tutor_users ManyToManyField

from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('core', '0019_certificatetemplate_certificatecode'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.RemoveField(
            model_name='course',
            name='tutor_user',
        ),
        migrations.AddField(
            model_name='course',
            name='tutor_users',
            field=models.ManyToManyField(blank=True, related_name='taught_courses', to=settings.AUTH_USER_MODEL, help_text='Staff accounts that get tutor-dashboard access to this course'),
        ),
    ]
