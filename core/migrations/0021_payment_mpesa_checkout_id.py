from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('core', '0020_course_multiple_tutors'),
    ]

    operations = [
        migrations.AddField(
            model_name='payment',
            name='mpesa_checkout_id',
            field=models.CharField(blank=True, db_index=True, max_length=100),
        ),
    ]
