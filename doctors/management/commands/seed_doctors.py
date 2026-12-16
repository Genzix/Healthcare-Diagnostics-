"""
Demo data for the doctors module: specialities, a few doctors with weekly
hours, and a login for each (password printed once).

    python manage.py seed_doctors              # idempotent; skips doctors that exist
    python manage.py seed_doctors --password Doc@12345
"""
import datetime as dt

from django.core.management.base import BaseCommand

from doctors.models import Doctor, Specialization
from doctors.services import provision_doctor_login, replace_schedule

SPECIALITIES = [
    ('General Physician', 'stethoscope'), ('Paediatrics', 'baby'), ('Dermatology', 'sparkles'),
    ('Gynaecology', 'heart-pulse'), ('Cardiology', 'heart'), ('Orthopaedics', 'bone'),
    ('ENT', 'ear'), ('Psychiatry', 'brain'),
]

T = dt.time
WEEKDAYS = range(0, 5)
DOCTORS = [
    dict(full_name='Anita Rao', gender='FEMALE', registration_number='TSMC-48211', phone='+919100000101',
         qualifications='MBBS, MD (General Medicine)', experience_years=12, languages=['English', 'Telugu', 'Hindi'],
         city='Hyderabad', clinic_name='1MinDoc Clinic, Madhapur', clinic_address='Plot 12, Madhapur, Hyderabad',
         pincode='500081', video_fee=299, clinic_fee=500, is_featured=True, specs=['General Physician'],
         bio='Family physician focused on fevers, diabetes, BP and preventive care.',
         hours=[(d, T(9), T(13), 'BOTH') for d in WEEKDAYS] + [(d, T(17), T(20), 'VIDEO') for d in WEEKDAYS] + [(5, T(10), T(13), 'BOTH')]),
    dict(full_name='Vikram Reddy', gender='MALE', registration_number='TSMC-51907', phone='+919100000102',
         qualifications='MBBS, DCH, MD (Paediatrics)', experience_years=9, languages=['English', 'Telugu'],
         city='Hyderabad', clinic_name='Little Steps Child Clinic', clinic_address='Road 36, Jubilee Hills, Hyderabad',
         pincode='500033', video_fee=399, clinic_fee=600, specs=['Paediatrics'],
         bio='Newborn care, vaccinations, growth and nutrition.',
         hours=[(d, T(10), T(14), 'CLINIC') for d in WEEKDAYS] + [(d, T(18), T(20), 'VIDEO') for d in range(0, 6)]),
    dict(full_name='Sneha Kulkarni', gender='FEMALE', registration_number='KMC-77310', phone='+919100000103',
         qualifications='MBBS, MD (Dermatology)', experience_years=7, languages=['English', 'Hindi', 'Kannada'],
         city='Bengaluru', clinic_name='SkinFirst, Indiranagar', clinic_address='100 Feet Rd, Indiranagar, Bengaluru',
         pincode='560038', video_fee=349, clinic_fee=700, offers_clinic=True, specs=['Dermatology'],
         bio='Acne, hair fall, eczema and allergy care.',
         hours=[(d, T(11), T(15), 'BOTH') for d in (0, 2, 4)] + [(5, T(9), T(12), 'VIDEO')]),
    dict(full_name='Rahul Mehta', gender='MALE', registration_number='MMC-20934', phone='+919100000104',
         qualifications='MBBS, MD, DM (Cardiology)', experience_years=15, languages=['English', 'Hindi', 'Marathi'],
         city='Hyderabad', clinic_name='HeartCare Centre', clinic_address='Banjara Hills, Hyderabad',
         pincode='500034', video_fee=599, clinic_fee=900, is_featured=True, specs=['Cardiology', 'General Physician'],
         bio='Chest pain, BP, cholesterol and post-cardiac care.',
         hours=[(d, T(16), T(19), 'BOTH') for d in WEEKDAYS]),
]


class Command(BaseCommand):
    help = 'Create demo specialities and doctors with weekly hours and logins.'

    def add_arguments(self, parser):
        parser.add_argument('--password', default=None, help='Use this password for every new doctor login')

    def handle(self, *args, **opts):
        specs = {}
        for i, (name, icon) in enumerate(SPECIALITIES):
            specs[name], _ = Specialization.objects.get_or_create(name=name, defaults={'icon': icon, 'display_order': i})

        for data in DOCTORS:
            data = dict(data)
            spec_names, hours = data.pop('specs'), data.pop('hours')
            if Doctor.objects.filter(registration_number=data['registration_number']).exists():
                self.stdout.write(f"  skip  Dr. {data['full_name']} (exists)")
                continue
            doctor = Doctor.objects.create(status=Doctor.STATUS_ACTIVE, **data)
            doctor.specializations.set([specs[n] for n in spec_names])
            replace_schedule(doctor, [dict(weekday=w, start_time=s, end_time=e, mode=m) for w, s, e, m in hours])
            _, pw = provision_doctor_login(doctor, opts['password'])
            self.stdout.write(self.style.SUCCESS(
                f"  added Dr. {doctor.full_name}  login {doctor.user.phone_number}  password {pw or '(existing account)'}"
            ))
