"""
Repair accounts that were wrongly turned into DOCTOR.

Creating a doctor whose phone/email matched an existing account used to set
that account's role to DOCTOR, so the person's next patient login landed in the
doctor portal. Doctor access now comes from the linked Doctor profile, and the
account keeps its own role. This puts those accounts back to PATIENT:

- an account that existed before its doctor profile was created, and
- a DOCTOR account with no doctor profile at all.

Accounts created for a doctor (joined after the profile) stay DOCTOR.
"""
from django.db import migrations


def restore_patient_roles(apps, schema_editor):
    User = apps.get_model('accounts', 'User')
    Doctor = apps.get_model('doctors', 'Doctor')

    linked = {}
    for user_id, created_at in Doctor.objects.exclude(user=None).values_list('user_id', 'created_at'):
        linked[user_id] = created_at

    fix = []
    for user in User.objects.filter(role='DOCTOR').only('id', 'date_joined'):
        profile_created = linked.get(user.id)
        if profile_created is None or user.date_joined < profile_created:
            fix.append(user.id)
    if fix:
        User.objects.filter(id__in=fix).update(role='PATIENT')


class Migration(migrations.Migration):

    dependencies = [
        ('doctors', '0001_initial'),
        ('accounts', '0008_user_guardian'),
    ]

    operations = [
        migrations.RunPython(restore_patient_roles, migrations.RunPython.noop),
    ]
