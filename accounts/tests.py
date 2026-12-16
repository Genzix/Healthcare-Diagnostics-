from datetime import timedelta
from django.test import TestCase
from django.utils import timezone
from django.contrib.auth import get_user_model
from rest_framework.test import APIClient
from rest_framework import status

from .models import PhoneOTP
from .services import (
    normalize_phone_number,
    create_and_send_registration_otp,
    verify_registration_otp,
    create_user_account,
)

User = get_user_model()


class AccountsRegistrationTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.test_phone = "+919876543210"

    def test_normalize_phone_number(self):
        self.assertEqual(normalize_phone_number(" +91 98765-43210 "), "+919876543210")
        self.assertEqual(normalize_phone_number("(987) 654-3210"), "9876543210")

    def test_create_and_send_registration_otp(self):
        otp_record, err = create_and_send_registration_otp(self.test_phone)
        self.assertIsNone(err)
        self.assertIsNotNone(otp_record)
        self.assertEqual(otp_record.phone_number, self.test_phone)
        self.assertEqual(len(otp_record.otp_code), 6)
        self.assertFalse(otp_record.is_verified)

    def test_verify_registration_otp_success(self):
        otp_record, _ = create_and_send_registration_otp(self.test_phone)
        verified_record, err = verify_registration_otp(self.test_phone, otp_record.otp_code)
        self.assertIsNone(err)
        self.assertTrue(verified_record.is_verified)

    def test_verify_registration_otp_invalid_code(self):
        otp_record, _ = create_and_send_registration_otp(self.test_phone)
        verified_record, err = verify_registration_otp(self.test_phone, "000000")
        self.assertIsNone(verified_record)
        self.assertIn("Invalid OTP code", err)

        # Check attempt count incremented
        otp_record.refresh_from_db()
        self.assertEqual(otp_record.attempts, 1)

    def test_verify_registration_otp_expired(self):
        otp_record, _ = create_and_send_registration_otp(self.test_phone)
        otp_record.expires_at = timezone.now() - timedelta(minutes=1)
        otp_record.save()

        verified_record, err = verify_registration_otp(self.test_phone, otp_record.otp_code)
        self.assertIsNone(verified_record)
        self.assertIn("expired", err.lower())

    def test_create_user_account(self):
        user_data = {
            'first_name': 'Alice',
            'last_name': 'Smith',
            'email': 'alice@example.com',
            'role': 'PATIENT'
        }
        user, _ = create_user_account(self.test_phone, user_data=user_data)
        self.assertEqual(user.phone_number, self.test_phone)
        self.assertEqual(user.first_name, 'Alice')
        self.assertTrue(user.is_phone_verified)
        self.assertEqual(user.role, 'PATIENT')

    def test_register_cannot_pick_a_privileged_role(self):
        for role in ('ADMIN', 'DOCTOR', 'LAB_STAFF'):
            res = self.client.post('/api/register/send-otp/', {
                'phone_number': '+919999911111', 'first_name': 'Mallory', 'role': role,
            }, format='json')
            self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST, role)

    def test_create_user_account_ignores_role_and_keeps_existing_role(self):
        user, _ = create_user_account(self.test_phone, user_data={'first_name': 'Alice', 'role': 'ADMIN'})
        self.assertEqual(user.role, 'PATIENT')
        user.role = 'LAB_STAFF'
        user.save(update_fields=['role'])
        user, _ = create_user_account(self.test_phone, user_data={'role': 'PATIENT'})
        self.assertEqual(user.role, 'LAB_STAFF')

    def test_api_send_otp_endpoint(self):
        url = '/api/register/send-otp/'
        payload = {
            'phone_number': '+919999988888',
            'first_name': 'Bob',
            'role': 'PATIENT'
        }
        response = self.client.post(url, payload, format='json')
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(response.data.get('success'))

    def test_api_verify_otp_endpoint(self):
        # 1. Send OTP
        send_url = '/api/register/send-otp/'
        send_res = self.client.post(send_url, {'phone_number': '+919111122222'}, format='json')
        self.assertEqual(send_res.status_code, status.HTTP_200_OK)

        otp_code = PhoneOTP.objects.filter(phone_number='+919111122222').latest('created_at').otp_code

        # 2. Verify OTP
        verify_url = '/api/register/verify-otp/'
        verify_res = self.client.post(
            verify_url,
            {
                'phone_number': '+919111122222',
                'otp': otp_code,
                'first_name': 'Charlie',
                'last_name': 'Brown'
            },
            format='json'
        )
        self.assertEqual(verify_res.status_code, status.HTTP_201_CREATED)
        self.assertTrue(verify_res.data.get('success'))
        self.assertEqual(verify_res.data['user']['phone_number'], '+919111122222')
        self.assertEqual(verify_res.data['user']['first_name'], 'Charlie')

    def test_login_flow(self):
        # 1. Create verified user
        User.objects.create_user(
            phone_number='+919222233333',
            password='Password123!',
            is_phone_verified=True
        )

        # 2. Request Login OTP
        login_send_res = self.client.post(
            '/api/login/send-otp/',
            {'phone_number': '+919222233333'},
            format='json'
        )
        self.assertEqual(login_send_res.status_code, status.HTTP_200_OK)

        login_otp = PhoneOTP.objects.filter(
            phone_number='+919222233333',
            purpose='LOGIN'
        ).latest('created_at').otp_code

        # 3. Verify Login OTP
        login_verify_res = self.client.post(
            '/api/login/verify-otp/',
            {
                'phone_number': '+919222233333',
                'otp': login_otp
            },
            format='json'
        )
        self.assertEqual(login_verify_res.status_code, status.HTTP_200_OK)
        self.assertTrue(login_verify_res.data.get('success'))
        self.assertIn('tokens', login_verify_res.data)
        self.assertIn('access', login_verify_res.data['tokens'])
        self.assertIn('refresh', login_verify_res.data['tokens'])

        access_token = login_verify_res.data['tokens']['access']
        refresh_token = login_verify_res.data['tokens']['refresh']

        # 4. Access protected profile using JWT Bearer token
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {access_token}')
        profile_res = self.client.get('/api/profile/')
        self.assertEqual(profile_res.status_code, status.HTTP_200_OK)
        self.assertEqual(profile_res.data['user']['phone_number'], '+919222233333')

        # 5. Refresh JWT Access Token
        self.client.credentials()  # clear credentials
        refresh_res = self.client.post('/api/token/refresh/', {'refresh': refresh_token}, format='json')
        self.assertEqual(refresh_res.status_code, status.HTTP_200_OK)
        self.assertIn('access', refresh_res.data)

        # 6. Verify JWT Token
        verify_res = self.client.post('/api/token/verify/', {'token': access_token}, format='json')
        self.assertEqual(verify_res.status_code, status.HTTP_200_OK)


class HealthCardTests(TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        from accounts.models import ensure_health_card_tables
        ensure_health_card_tables()

    def setUp(self):
        self.client = APIClient()
        self.user = User.objects.create_user(
            phone_number='+919876500001',
            first_name='Habhi',
            last_name='Kumar',
            gender='MALE',
            date_of_birth='2004-05-15',
            is_phone_verified=True
        )
        self.client.force_authenticate(user=self.user)

    def test_health_card_full_flow(self):
        # 1. GET initial Health Card
        res = self.client.get('/api/health-card/')
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res.data['health_card']['header']['patient_name'], 'Habhi Kumar')
        self.assertEqual(res.data['health_card']['header']['avatar_initial'], 'H')
        self.assertEqual(res.data['health_card']['header']['gender'], 'Male')

        # 2. PATCH Profile (blood group & emergency contact)
        patch_res = self.client.patch('/api/health-card/profile/', {
            'blood_group': 'O+',
            'emergency_contact_name': 'Rajesh Kumar',
            'emergency_contact_phone': '+919876500002'
        }, format='json')
        self.assertEqual(patch_res.status_code, status.HTTP_200_OK)
        self.assertEqual(patch_res.data['basic_profile']['blood_group'], 'O+')

        # 3. POST Body Metrics (height 175cm, weight 68kg)
        metric_res = self.client.post('/api/health-card/body-metrics/', {
            'height_cm': 175.0,
            'weight_kg': 68.0
        }, format='json')
        self.assertEqual(metric_res.status_code, status.HTTP_200_OK)
        self.assertEqual(metric_res.data['metrics']['bmi'], 22.2)
        self.assertEqual(metric_res.data['metrics']['bmi_category'], 'Normal')
        self.assertIsNotNone(metric_res.data['metrics']['bmr'])

        # 4. POST Vitals (BP, HR, SpO2, Temp)
        vitals_res = self.client.post('/api/health-card/vitals/', {
            'bp_systolic': 120,
            'bp_diastolic': 80,
            'heart_rate': 72,
            'spo2': 98,
            'temperature_f': 98.4
        }, format='json')
        self.assertEqual(vitals_res.status_code, status.HTTP_200_OK)
        self.assertEqual(vitals_res.data['vitals']['bp_display'], '120/80 mmHg')
        self.assertEqual(vitals_res.data['vitals']['heart_rate'], 72)

        # 5. POST Daily Activity (steps, water)
        act_res = self.client.post('/api/health-card/activity/', {
            'daily_steps': 8500,
            'daily_water_ml': 2500
        }, format='json')
        self.assertEqual(act_res.status_code, status.HTTP_200_OK)
        self.assertEqual(act_res.data['daily_activity']['daily_steps'], 8500)

        # 6. POST Sleep Tracking
        sleep_res = self.client.post('/api/health-card/sleep/', {
            'sleep_hours': 7.5,
            'sleep_quality': 'DEEP'
        }, format='json')
        self.assertEqual(sleep_res.status_code, status.HTTP_200_OK)
        self.assertEqual(sleep_res.data['sleep']['sleep_hours'], 7.5)

        # 7. GET Health Trends
        trend_res = self.client.get('/api/health-card/trends/?days=7')
        self.assertEqual(trend_res.status_code, status.HTTP_200_OK)
        self.assertIn('chart_series', trend_res.data)

        # 8. POST Share Link (24-hour time-limited link)
        share_res = self.client.post('/api/health-card/share/', {
            'duration_hours': 24
        }, format='json')
        self.assertEqual(share_res.status_code, status.HTTP_201_CREATED)
        share_token = share_res.data['share_token']

        # 9. GET Public Shared Link (Unauthenticated view)
        public_client = APIClient()
        public_res = public_client.get(f'/api/health-card/share/{share_token}/')
        self.assertEqual(public_res.status_code, status.HTTP_200_OK)
        self.assertEqual(public_res.data['health_card']['header']['patient_name'], 'Habhi Kumar')
        self.assertEqual(public_res.data['health_card']['summary_pills']['blood'], 'O+')

        # 10. DELETE Revoke Share Link
        revoke_res = self.client.delete(f'/api/health-card/share/{share_token}/revoke/')
        self.assertEqual(revoke_res.status_code, status.HTTP_200_OK)

        # 11. Verify revoked link returns 410 Gone
        revoked_public_res = public_client.get(f'/api/health-card/share/{share_token}/')
        self.assertEqual(revoked_public_res.status_code, status.HTTP_410_GONE)


class SupportAndFAQTests(TestCase):
    def setUp(self):
        self.client = APIClient()

    def test_support_center_overview(self):
        res = self.client.get('/api/support/')
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertTrue(res.data['success'])
        self.assertEqual(res.data['app_info']['name'], '1MinDoc')
        self.assertEqual(res.data['app_info']['version'], '1.0.0')
        self.assertEqual(len(res.data['quick_links']), 4)
        self.assertEqual(len(res.data['featured_faqs']), 5)

    def test_faqs_list_and_search(self):
        res = self.client.get('/api/support/faqs/')
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertGreaterEqual(res.data['count'], 5)

        # Search for "book"
        search_res = self.client.get('/api/support/faqs/?search=book')
        self.assertEqual(search_res.status_code, status.HTTP_200_OK)
        self.assertGreaterEqual(search_res.data['count'], 1)

    def test_privacy_and_terms(self):
        priv_res = self.client.get('/api/support/privacy-policy/')
        self.assertEqual(priv_res.status_code, status.HTTP_200_OK)
        self.assertIn('content', priv_res.data)

        terms_res = self.client.get('/api/support/terms-conditions/')
        self.assertEqual(terms_res.status_code, status.HTTP_200_OK)
        self.assertIn('content', terms_res.data)

    def test_support_contact_inquiry(self):
        res = self.client.post('/api/support/contact/', {
            'name': 'Habhi',
            'phone': '+919876543210',
            'subject': 'Sample Collection Query',
            'message': 'Can I reschedule my phlebotomist visit to 10AM?'
        }, format='json')
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        self.assertTrue(res.data['success'])


class AdminPanelUsersAndFamilyTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.user = User.objects.create_user(
            phone_number='+919876543210',
            first_name='Habhi',
            last_name='Kumar',
            gender='MALE',
            is_phone_verified=True
        )
        from accounts.models import FamilyMember
        self.family = FamilyMember.objects.create(
            user=self.user,
            name='Anita Kumar',
            relationship='SPOUSE',
            gender='FEMALE',
            contact_number='+919876543211'
        )

    def test_admin_users_list_and_search(self):
        res = self.client.get('/api/admin/users/')
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertGreaterEqual(res.data['count'], 1)
        self.assertEqual(res.data['users'][0]['phone_number'], '+919876543210')
        self.assertEqual(res.data['users'][0]['name'], 'Habhi Kumar')

        # Test search filter
        search_res = self.client.get('/api/admin/users/?search=Habhi')
        self.assertEqual(search_res.status_code, status.HTTP_200_OK)
        self.assertGreaterEqual(search_res.data['count'], 1)

    def test_admin_family_members_list_and_search(self):
        res = self.client.get('/api/admin/family-members/')
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertGreaterEqual(res.data['count'], 1)
        self.assertEqual(res.data['family_members'][0]['name'], 'Anita Kumar')
        self.assertEqual(res.data['family_members'][0]['primary_account'], '+919876543210')
        self.assertEqual(res.data['family_members'][0]['account_status'], 'Active')

        # Test search filter
        search_res = self.client.get('/api/admin/family-members/?search=Anita')
        self.assertEqual(search_res.status_code, status.HTTP_200_OK)
        self.assertGreaterEqual(search_res.data['count'], 1)

    def test_admin_separate_login_and_me_check(self):
        # 1. Attempt admin login as a normal patient via email -> 403 Forbidden
        self.user.email = 'patient@example.com'
        self.user.set_password('PatientPass123')
        self.user.save()
        bad_login = self.client.post('/api/admin/login/', {
            'email': 'patient@example.com',
            'password': 'PatientPass123'
        }, format='json')
        self.assertEqual(bad_login.status_code, status.HTTP_403_FORBIDDEN)
        self.assertIn("Access denied", bad_login.data['message'])

        # 2. Missing email validation -> 400 Bad Request
        no_email = self.client.post('/api/admin/login/', {
            'password': 'SomePassword'
        }, format='json')
        self.assertEqual(no_email.status_code, status.HTTP_400_BAD_REQUEST)

        # 3. Create actual Administrator user with email
        admin = User.objects.create_superuser(
            phone_number='+919000000001',
            password='AdminPassSecure123'
        )
        admin.email = 'admin@1mindoc.com'
        admin.save()

        # 4. Successful Admin Login via EMAIL
        login_res = self.client.post('/api/admin/login/', {
            'email': 'admin@1mindoc.com',
            'password': 'AdminPassSecure123'
        }, format='json')
        self.assertEqual(login_res.status_code, status.HTTP_200_OK)
        self.assertTrue(login_res.data['is_admin'])
        token = login_res.data['tokens']['access']

        # 5. Dedicated Admin Me Profile Check
        admin_client = APIClient()
        admin_client.credentials(HTTP_AUTHORIZATION=f'Bearer {token}')
        me_res = admin_client.get('/api/admin/me/')
        self.assertEqual(me_res.status_code, status.HTTP_200_OK)
        self.assertTrue(me_res.data['is_admin'])
        self.assertEqual(me_res.data['admin']['email'], 'admin@1mindoc.com')
        self.assertEqual(me_res.data['admin']['role'], 'ADMIN')
        self.assertTrue(me_res.data['admin']['is_staff'])

        # 6. Normal patient calls /api/admin/me/ -> 403 Forbidden
        patient_client = APIClient()
        patient_client.force_authenticate(user=self.user)
        patient_me = patient_client.get('/api/admin/me/')
        self.assertEqual(patient_me.status_code, status.HTTP_403_FORBIDDEN)





class FamilyMemberPhoneVerificationTests(TestCase):
    """Adults need an OTP-verified phone; children / minors may skip it."""

    SEND = '/api/family-members/phone/send-otp/'
    VERIFY = '/api/family-members/phone/verify-otp/'
    LIST = '/api/family-members/'

    def setUp(self):
        from django.test import override_settings
        self._settings = override_settings(OTP_RESEND_WAIT_SECONDS=0)
        self._settings.enable()
        self.addCleanup(self._settings.disable)
        self.user = User.objects.create_user(phone_number='+919876543210', first_name='Asha', is_phone_verified=True)
        self.client = APIClient()
        self.client.force_authenticate(self.user)

    def _otp(self, phone):
        return PhoneOTP.objects.filter(purpose='FAMILY_MEMBER', phone_number=phone).latest('created_at')

    def _verified_token(self, phone='9123456780'):
        self.assertEqual(self.client.post(self.SEND, {'phone_number': phone}).status_code, 200)
        otp = self._otp('+91' + phone[-10:])
        res = self.client.post(self.VERIFY, {'phone_number': phone, 'otp': otp.otp_code})
        self.assertEqual(res.status_code, 200, res.data)
        return res.data['verification_token']

    def _adult(self, **extra):
        return {'name': 'Ravi', 'relationship': 'SPOUSE', 'gender': 'MALE', 'date_of_birth': '1990-01-01', **extra}

    def test_adult_requires_phone(self):
        res = self.client.post(self.LIST, self._adult(), format='json')
        self.assertEqual(res.status_code, 400)
        self.assertIn('phone_number', res.data['errors'])

    def test_adult_with_unverified_phone_rejected(self):
        res = self.client.post(self.LIST, self._adult(phone_number='+919123456780'), format='json')
        self.assertEqual(res.status_code, 400)
        self.assertIn('Verify', str(res.data['errors']['phone_number']))

    def test_child_without_phone_allowed(self):
        res = self.client.post(self.LIST, {'name': 'Kid', 'relationship': 'CHILD', 'gender': 'FEMALE', 'date_of_birth': '2018-05-05'}, format='json')
        self.assertEqual(res.status_code, 201, res.data)
        self.assertFalse(res.data['family_member']['phone_required'])

    def test_minor_sibling_without_phone_allowed(self):
        dob = (timezone.localdate() - timedelta(days=365 * 12)).isoformat()
        res = self.client.post(self.LIST, {'name': 'Bro', 'relationship': 'SIBLING', 'gender': 'MALE', 'date_of_birth': dob}, format='json')
        self.assertEqual(res.status_code, 201, res.data)

    def test_full_flow_creates_verified_member(self):
        token = self._verified_token()
        res = self.client.post(self.LIST, self._adult(phone_number='9123456780', phone_verification_token=token), format='json')
        self.assertEqual(res.status_code, 201, res.data)
        m = res.data['family_member']
        self.assertEqual(m['phone_number'], '+919123456780')
        self.assertTrue(m['is_phone_verified'])
        self.assertNotIn('phone_verification_token', m)

    def test_token_is_single_use(self):
        token = self._verified_token()
        self.client.post(self.LIST, self._adult(phone_number='9123456780', phone_verification_token=token), format='json')
        res = self.client.post(self.LIST, self._adult(name='Other', phone_number='9123456780', phone_verification_token=token), format='json')
        self.assertEqual(res.status_code, 400)

    def test_token_bound_to_phone(self):
        token = self._verified_token('9123456780')
        res = self.client.post(self.LIST, self._adult(phone_number='9000000001', phone_verification_token=token), format='json')
        self.assertEqual(res.status_code, 400)
        self.assertIn('not the one verified', str(res.data['errors']['phone_number']))

    def test_token_bound_to_account(self):
        token = self._verified_token()
        other = User.objects.create_user(phone_number='+919000000099', is_phone_verified=True)
        c = APIClient(); c.force_authenticate(other)
        res = c.post(self.LIST, self._adult(phone_number='9123456780', phone_verification_token=token), format='json')
        self.assertEqual(res.status_code, 400)

    def test_own_number_rejected(self):
        res = self.client.post(self.SEND, {'phone_number': '9876543210'})
        self.assertEqual(res.status_code, 400)
        self.assertEqual(res.data['code'], 'own_phone')

    def test_wrong_otp_counts_attempts_then_locks(self):
        self.client.post(self.SEND, {'phone_number': '9123456780'})
        for i in range(4):
            res = self.client.post(self.VERIFY, {'phone_number': '9123456780', 'otp': '000000' if self._otp('+919123456780').otp_code != '000000' else '111111'})
            self.assertEqual(res.data['code'], 'otp_mismatch')
        res = self.client.post(self.VERIFY, {'phone_number': '9123456780', 'otp': '000000' if self._otp('+919123456780').otp_code != '000000' else '111111'})
        self.assertEqual(res.data['code'], 'otp_locked')
        res = self.client.post(self.VERIFY, {'phone_number': '9123456780', 'otp': self._otp('+919123456780').otp_code})
        self.assertEqual(res.data['code'], 'otp_locked')

    def test_resend_cooldown(self):
        from django.test import override_settings
        with override_settings(OTP_RESEND_WAIT_SECONDS=60):
            self.client.post(self.SEND, {'phone_number': '9123456780'})
            res = self.client.post(self.SEND, {'phone_number': '9123456780'})
        self.assertEqual(res.status_code, 429)
        self.assertEqual(res.data['code'], 'resend_cooldown')
        self.assertIn('Retry-After', res)

    def test_new_code_invalidates_previous(self):
        self.client.post(self.SEND, {'phone_number': '9123456780'})
        old = self._otp('+919123456780').otp_code
        self.client.post(self.SEND, {'phone_number': '9123456780'})
        new = self._otp('+919123456780').otp_code
        if old != new:
            PhoneOTP.objects.filter(otp_code=new).update(otp_code='999999' if old != '999999' else '888888')
            res = self.client.post(self.VERIFY, {'phone_number': '9123456780', 'otp': old})
            self.assertEqual(res.data['code'], 'otp_mismatch')

    def test_duplicate_number_in_family_rejected(self):
        token = self._verified_token()
        self.client.post(self.LIST, self._adult(phone_number='9123456780', phone_verification_token=token), format='json')
        res = self.client.post(self.SEND, {'phone_number': '+91 91234 56780'})
        self.assertEqual(res.data['code'], 'duplicate_phone')

    def test_edit_without_changing_verified_phone_needs_no_otp(self):
        token = self._verified_token()
        mid = self.client.post(self.LIST, self._adult(phone_number='9123456780', phone_verification_token=token), format='json').data['family_member']['id']
        res = self.client.put(f'{self.LIST}{mid}/', self._adult(name='Ravi Kumar', phone_number='+919123456780'), format='json')
        self.assertEqual(res.status_code, 200, res.data)
        self.assertTrue(res.data['family_member']['is_phone_verified'])

    def test_edit_changing_phone_needs_new_otp(self):
        token = self._verified_token()
        mid = self.client.post(self.LIST, self._adult(phone_number='9123456780', phone_verification_token=token), format='json').data['family_member']['id']
        res = self.client.put(f'{self.LIST}{mid}/', self._adult(phone_number='9000000001'), format='json')
        self.assertEqual(res.status_code, 400)

    def test_changing_child_to_spouse_requires_phone(self):
        mid = self.client.post(self.LIST, {'name': 'Kid', 'relationship': 'CHILD', 'gender': 'FEMALE', 'date_of_birth': '2018-05-05'}, format='json').data['family_member']['id']
        res = self.client.patch(f'{self.LIST}{mid}/', {'relationship': 'SPOUSE', 'date_of_birth': '1990-01-01'}, format='json')
        self.assertEqual(res.status_code, 400)
        self.assertIn('phone_number', res.data['errors'])

    def test_send_requires_auth(self):
        res = APIClient().post(self.SEND, {'phone_number': '9123456780'})
        self.assertIn(res.status_code, (401, 403))


from unittest import mock  # noqa: E402


class SavedAddressTests(TestCase):
    URL = '/api/addresses/'

    def setUp(self):
        self.user = User.objects.create_user(phone_number='+919876543210', first_name='Asha', is_phone_verified=True)
        self.client = APIClient()
        self.client.force_authenticate(self.user)

    def _body(self, **kw):
        return {
            'label': 'HOME', 'house': 'Flat 402, Sai Residency', 'area': 'MVP Colony', 'landmark': 'Opp. park',
            'city': 'Visakhapatnam', 'state': 'Andhra Pradesh', 'pincode': '530017',
            'latitude': 17.7409123456789, 'longitude': 83.3360987654321, 'location_source': 'GPS', **kw,
        }

    def _add(self, **kw):
        return self.client.post(self.URL, self._body(**kw), format='json')

    def test_first_address_becomes_default_and_mirrors_profile(self):
        res = self._add()
        self.assertEqual(res.status_code, 201, res.data)
        a = res.data['address']
        self.assertTrue(a['is_default'])
        self.assertEqual(str(a['latitude']), '17.740912')  # rounded to 6 dp
        self.user.refresh_from_db()
        self.assertEqual(self.user.pincode, '530017')
        self.assertIn('Flat 402', self.user.address)

    def test_location_required(self):
        res = self._add(latitude=None, longitude=None)
        self.assertEqual(res.status_code, 400)
        self.assertIn('latitude', res.data['errors'])

    def test_outside_india_rejected(self):
        res = self._add(latitude=51.5, longitude=-0.12)
        self.assertEqual(res.status_code, 400)

    def test_invalid_pincode(self):
        self.assertEqual(self._add(pincode='012345').status_code, 400)

    def test_second_home_conflicts_then_replace(self):
        first = self._add().data['address']['id']
        res = self._add(house='New house')
        self.assertEqual(res.status_code, 409)
        self.assertEqual(res.data['code'], 'label_taken')
        self.assertEqual(res.data['existing_id'], first)
        res = self.client.post(self.URL + '?replace_label=true', self._body(house='New house'), format='json')
        self.assertEqual(res.status_code, 201, res.data)
        from accounts.models import UserAddress
        old = UserAddress.objects.get(pk=first)
        self.assertEqual(old.label, 'OTHER')

    def test_other_requires_name_and_allows_many(self):
        self.assertEqual(self._add(label='OTHER').status_code, 400)
        self.assertEqual(self._add(label='OTHER', custom_label="Mom's").status_code, 201)
        self.assertEqual(self._add(label='OTHER', custom_label='Gym').status_code, 201)

    def test_set_default_is_exclusive(self):
        a = self._add().data['address']['id']
        b = self._add(label='WORK', city='Hyderabad', pincode='500081').data['address']['id']
        res = self.client.post(f'{self.URL}{b}/set-default/')
        self.assertEqual(res.status_code, 200)
        defaults = [x['id'] for x in res.data['addresses'] if x['is_default']]
        self.assertEqual(defaults, [b])
        self.assertEqual(res.data['addresses'][0]['id'], b)  # default listed first
        self.user.refresh_from_db()
        self.assertEqual(self.user.city, 'Hyderabad')
        self.assertNotEqual(a, b)

    def test_delete_default_promotes_another(self):
        a = self._add().data['address']['id']
        b = self._add(label='WORK').data['address']['id']
        res = self.client.delete(f'{self.URL}{a}/')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data['new_default_id'], b)

    def test_cannot_touch_other_users_address(self):
        a = self._add().data['address']['id']
        other = User.objects.create_user(phone_number='+919000000001', is_phone_verified=True)
        c = APIClient(); c.force_authenticate(other)
        self.assertEqual(c.patch(f'{self.URL}{a}/', {'house': 'x'}, format='json').status_code, 404)
        self.assertEqual(c.delete(f'{self.URL}{a}/').status_code, 404)

    def test_receiver_phone_needs_name(self):
        res = self._add(receiver_phone='9123456780')
        self.assertEqual(res.status_code, 400)
        res = self._add(receiver_phone='9123456780', receiver_name='Ravi')
        self.assertEqual(res.data['address']['receiver_phone'], '+919123456780')

    def test_legacy_address_must_be_pinned_on_edit(self):
        from accounts.models import UserAddress
        legacy = UserAddress.objects.create(user=self.user, house='16-32', city='Anakapalli', pincode='531001', location_source='LEGACY', is_default=True)
        res = self.client.patch(f'{self.URL}{legacy.pk}/', {'house': '16-33'}, format='json')
        self.assertEqual(res.status_code, 400)
        res = self.client.patch(f'{self.URL}{legacy.pk}/', {'house': '16-33', 'latitude': 17.69, 'longitude': 83.0, 'location_source': 'MAP'}, format='json')
        self.assertEqual(res.status_code, 200, res.data)

    @mock.patch('accounts.addresses.requests.get')
    def test_reverse_geocode_parses_and_caches(self, get):
        from django.core.cache import cache
        cache.clear()
        get.return_value.json.return_value = {
            'lat': '17.74', 'lon': '83.33', 'display_name': 'MVP Colony, Visakhapatnam',
            'address': {'road': 'Sector 6', 'suburb': 'MVP Colony', 'city': 'Visakhapatnam', 'state': 'Andhra Pradesh', 'postcode': '530017', 'country_code': 'in'},
        }
        get.return_value.raise_for_status.return_value = None
        res = self.client.get('/api/addresses/reverse-geocode/?lat=17.7409&lng=83.3361')
        self.assertEqual(res.status_code, 200, res.data)
        r = res.data['result']
        self.assertEqual(r['pincode'], '530017')
        self.assertEqual(r['city'], 'Visakhapatnam')
        self.assertEqual(r['latitude'], 17.7409)  # user's pin, not the geocoder's
        self.client.get('/api/addresses/reverse-geocode/?lat=17.7409&lng=83.3361')
        self.assertEqual(get.call_count, 1)

    @mock.patch('accounts.addresses.requests.get')
    def test_geocoder_down_returns_503(self, get):
        import requests as rq
        from django.core.cache import cache
        cache.clear()
        get.side_effect = rq.ConnectionError('down')
        res = self.client.get('/api/addresses/search/?q=mvp colony')
        self.assertEqual(res.status_code, 503)
        self.assertEqual(res.data['code'], 'geocoder_unavailable')

    def test_short_search_returns_empty_without_calling_provider(self):
        with mock.patch('accounts.addresses.requests.get') as get:
            res = self.client.get('/api/addresses/search/?q=mv')
        self.assertEqual(res.data['results'], [])
        get.assert_not_called()

    def test_legacy_profile_address_migration(self):
        import importlib
        from django.apps import apps as global_apps
        from accounts.models import UserAddress
        mig = importlib.import_module('accounts.migrations.0007_migrate_profile_addresses')
        u = User.objects.create_user(phone_number='+919000000055', address='16-32, mvpeta, Anakapalli, 531001', city='Anakapalli', pincode='531001')
        User.objects.create_user(phone_number='+919000000056', address='somewhere', city='', pincode='')  # skipped
        mig.forwards(global_apps, None)
        mig.forwards(global_apps, None)  # idempotent
        rows = UserAddress.objects.filter(user=u)
        self.assertEqual(rows.count(), 1)
        a = rows.get()
        self.assertEqual((a.house, a.area, a.pincode, a.is_default, a.has_location), ('16-32', 'mvpeta', '531001', True, False))


# ============================================================================
# SMS gateway + OTP delivery
# ============================================================================

import requests as _requests  # noqa: E402
from django.test import override_settings  # noqa: E402

from . import sms  # noqa: E402

AOC = dict(SMS_PROVIDER='aoc', SMS_API_KEY='test-key-123', SMS_SENDER='CHAKRM', SMS_ROUTE='TRANS',
           SMS_API_URL='https://gw.example/v1/sms', SMS_MAX_RETRIES=2, OTP_RESEND_WAIT_SECONDS=60)


def _resp(status_code=200, body=None, text=None):
    r = mock.Mock(status_code=status_code)
    if body is not None:
        import json
        r.text = json.dumps(body)
        r.json.return_value = body
    else:
        r.text = text or ''
        r.json.side_effect = ValueError
    return r


@override_settings(**AOC)
@mock.patch('accounts.sms.time.sleep')
class SmsGatewayTests(TestCase):

    def test_msisdn_formats(self, _sleep):
        for raw in ('9876543210', '+91 98765-43210', '09876543210', '919876543210', '0091 9876543210'):
            self.assertEqual(sms.to_msisdn(raw), '919876543210')
        for bad in ('12345', '+15551234567', '5876543210', ''):
            with self.assertRaises(ValueError):
                sms.to_msisdn(bad)

    @mock.patch('accounts.sms.requests.get')
    def test_request_matches_gateway_contract(self, get, _sleep):
        get.return_value = _resp(body={'status': 'success', 'data': [{'id': 'm-1'}]})
        res = sms.send_otp('+919876543210', '584920')
        self.assertEqual((res.status, res.message_id), (sms.SENT, 'm-1'))
        url = get.call_args.args[0]
        self.assertEqual(url, 'https://gw.example/v1/sms?apikey=test-key-123&sender=CHAKRM&type=TRANS&to=919876543210'
                              '&text=Dear%20Customer%2C%20OTP%20for%20your%20mobile%20number%20verification%20is%20'
                              '584920.%20Regards%2C%20The%20Chakra.')
        self.assertIsNotNone(get.call_args.kwargs['timeout'])

    @mock.patch('accounts.sms.requests.get')
    def test_gateway_error_bodies_fail(self, get, _sleep):
        for r in (_resp(body={'status': 'error', 'message': 'Invalid API key'}),
                  _resp(body={'error': 'Insufficient balance'}),
                  _resp(401, body={'message': 'unauthorized'}),
                  _resp(text='ERROR: invalid sender')):
            get.return_value = r
            self.assertEqual(sms.send_otp('9876543210', '111111').status, sms.FAILED)

    @mock.patch('accounts.sms.requests.get')
    def test_retries_connect_failures_then_succeeds(self, get, _sleep):
        get.side_effect = [_requests.exceptions.ConnectTimeout('x'), _resp(503, text='busy'),
                           _resp(body={'status': 'OK'})]
        self.assertEqual(sms.send_otp('9876543210', '111111').status, sms.SENT)
        self.assertEqual(get.call_count, 3)

    @mock.patch('accounts.sms.requests.get')
    def test_read_timeout_is_not_retried(self, get, _sleep):
        get.side_effect = _requests.exceptions.ReadTimeout('x')
        res = sms.send_otp('9876543210', '111111')
        self.assertEqual(res.status, sms.UNKNOWN)
        self.assertTrue(res.ok)
        self.assertEqual(get.call_count, 1)

    @mock.patch('accounts.sms.requests.get')
    def test_secrets_never_logged(self, get, _sleep):
        get.side_effect = _requests.exceptions.ConnectionError(
            'Max retries exceeded with url: /v1/sms?apikey=test-key-123 (NewConnectionError)')
        with self.assertLogs('accounts.sms', level='INFO') as logs:
            res = sms.send_otp('9876543210', '584920')
        self.assertEqual(res.status, sms.FAILED)
        joined = '\n'.join(logs.output)
        self.assertNotIn('test-key-123', joined)
        self.assertNotIn('584920', joined)
        self.assertNotIn('9876543210', joined)

    def test_missing_key_fails_cleanly(self, _sleep):
        with override_settings(SMS_API_KEY=''):
            self.assertEqual(sms.send_otp('9876543210', '111111').status, sms.FAILED)


@override_settings(**AOC)
@mock.patch('accounts.sms.time.sleep')
@mock.patch('accounts.sms.requests.get')
class OtpDeliveryTests(TestCase):
    def setUp(self):
        self.client = APIClient()

    def test_sms_failure_returns_503_and_allows_immediate_retry(self, get, _sleep):
        get.return_value = _resp(body={'status': 'failed', 'message': 'DLT template mismatch'})
        res = self.client.post('/api/register/send-otp/', {'phone_number': '+919811122233'}, format='json')
        self.assertEqual(res.status_code, 503)
        self.assertEqual(res.data['code'], 'sms_failed')
        self.assertFalse(PhoneOTP.objects.filter(phone_number='+919811122233').exists())

        get.return_value = _resp(body={'status': 'success'})
        res = self.client.post('/api/register/send-otp/', {'phone_number': '+919811122233'}, format='json')
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data['resend_after_seconds'], 60)
        self.assertEqual(res.data['otp_expiry_seconds'], 300)
        self.assertNotIn('debug_otp', res.data)
        otp = PhoneOTP.objects.get(phone_number='+919811122233')
        self.assertEqual(otp.metadata['sms']['status'], 'sent')

    def test_cooldown_is_429_with_retry_after(self, get, _sleep):
        get.return_value = _resp(body={'status': 'success'})
        self.client.post('/api/register/send-otp/', {'phone_number': '+919811122244'}, format='json')
        res = self.client.post('/api/register/resend-otp/', {'phone_number': '+919811122244'}, format='json')
        self.assertEqual(res.status_code, 429)
        self.assertEqual(res.data['code'], 'resend_cooldown')
        self.assertIn('Retry-After', res)
        self.assertRegex(res.data['message'], r'Please wait \d+ second')
        self.assertEqual(get.call_count, 1)

    def test_failed_resend_keeps_previous_code_valid(self, get, _sleep):
        get.return_value = _resp(body={'status': 'success'})
        first, _ = create_and_send_registration_otp('+919811122255')
        with override_settings(OTP_RESEND_WAIT_SECONDS=0):
            get.return_value = _resp(body={'status': 'error'})
            _, err = create_and_send_registration_otp('+919811122255')
        self.assertEqual(err.code, 'sms_failed')
        rec, err = verify_registration_otp('+919811122255', first.otp_code)
        self.assertIsNone(err)

    def test_successful_resend_retires_previous_code(self, get, _sleep):
        get.return_value = _resp(body={'status': 'success'})
        first, _ = create_and_send_registration_otp('+919811122266')
        with override_settings(OTP_RESEND_WAIT_SECONDS=0):
            second, _ = create_and_send_registration_otp('+919811122266')
        first.refresh_from_db()
        self.assertTrue(first.is_expired())
        self.assertFalse(second.is_expired())

    def test_hourly_cap(self, get, _sleep):
        get.return_value = _resp(body={'status': 'success'})
        with override_settings(OTP_RESEND_WAIT_SECONDS=0, OTP_MAX_SENDS_PER_PHONE_PER_HOUR=3):
            for _ in range(3):
                self.assertIsNone(create_and_send_registration_otp('+919811122277')[1])
            _, err = create_and_send_registration_otp('+919811122277')
        self.assertEqual((err.code, err.status), ('rate_limited', 429))
        self.assertEqual(get.call_count, 3)

    def test_wrong_code_lock_has_code(self, get, _sleep):
        get.return_value = _resp(body={'status': 'success'})
        otp, _ = create_and_send_registration_otp('+919811122288')
        wrong = '000000' if otp.otp_code != '000000' else '111111'
        for _ in range(otp.max_attempts - 1):
            self.assertEqual(verify_registration_otp('+919811122288', wrong)[1].code, 'otp_mismatch')
        self.assertEqual(verify_registration_otp('+919811122288', wrong)[1].code, 'otp_locked')
        self.assertEqual(verify_registration_otp('+919811122288', otp.otp_code)[1].code, 'otp_locked')

    def test_login_unknown_number_keeps_contract(self, get, _sleep):
        res = self.client.post('/api/login/send-otp/', {'phone_number': '+919811122299'}, format='json')
        self.assertEqual(res.status_code, 400)
        self.assertEqual(res.data['code'], 'no_account')
        self.assertIn('No account found', res.data['message'])
        get.assert_not_called()

    def test_family_otp_uses_dlt_template_and_handles_failure(self, get, _sleep):
        owner = User.objects.create_user(phone_number='+919876500000', first_name='Asha', is_phone_verified=True)
        self.client.force_authenticate(owner)
        get.return_value = _resp(body={'status': 'success'})
        res = self.client.post('/api/family-members/phone/send-otp/', {'phone_number': '9123400000'})
        self.assertEqual(res.status_code, 200, res.data)
        self.assertIn('text=Dear%20Customer%2C%20OTP', get.call_args.args[0])

        get.return_value = _resp(500, text='oops')
        with override_settings(OTP_RESEND_WAIT_SECONDS=0):
            res = self.client.post('/api/family-members/phone/send-otp/', {'phone_number': '9123400001'})
        self.assertEqual(res.status_code, 503)
        self.assertEqual(res.data['code'], 'sms_failed')


# ============================================================================
# Google Maps: autocomplete, place details, reverse geocode, pincode, fallback
# ============================================================================

def _gresp(body, status_code=200):
    r = mock.Mock(status_code=status_code)
    r.json.return_value = body
    return r


@override_settings(GOOGLE_MAPS_API_KEY='test-gmaps-key')
class GoogleMapsAddressTests(TestCase):
    def setUp(self):
        from django.core.cache import cache
        cache.clear()
        self.user = User.objects.create_user(phone_number='+919876500001', first_name='Ravi', is_phone_verified=True)
        self.client = APIClient()
        self.client.force_authenticate(self.user)
        patcher = mock.patch('accounts.google_maps._http')
        self.http = patcher.start().return_value
        self.addCleanup(patcher.stop)

    def test_autocomplete_uses_session_bias_and_parses_matches(self):
        self.http.request.return_value = _gresp({'suggestions': [
            {'placePrediction': {
                'placeId': 'ChIJabc1234567', 'distanceMeters': 820, 'types': ['sublocality'],
                'structuredFormat': {
                    'mainText': {'text': 'MVP Colony', 'matches': [{'endOffset': 3}]},  # startOffset omitted = 0
                    'secondaryText': {'text': 'Visakhapatnam, Andhra Pradesh'},
                },
            }},
            {'queryPrediction': {'text': {'text': 'mvp food'}}},  # ignored
        ]})
        res = self.client.get('/api/addresses/autocomplete/?q=mvp&lat=17.74&lng=83.33&session=abcDEF123456')
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data['provider'], 'google')
        [s] = res.data['results']
        self.assertEqual((s['place_id'], s['title'], s['matches'], s['distance_m']), ('g:ChIJabc1234567', 'MVP Colony', [[0, 3]], 820))
        body = self.http.request.call_args.kwargs['json']
        self.assertEqual(body['sessionToken'], 'abcDEF123456')
        self.assertEqual(body['includedRegionCodes'], ['in'])
        self.assertEqual(body['locationBias']['circle']['center'], {'latitude': 17.74, 'longitude': 83.33})
        self.assertEqual(self.http.request.call_args.kwargs['headers']['X-Goog-Api-Key'], 'test-gmaps-key')
        # Same query again is served from cache.
        self.client.get('/api/addresses/autocomplete/?q=MVP &lat=17.74&lng=83.33&session=other1234')
        self.assertEqual(self.http.request.call_count, 1)

    def test_bad_session_token_is_dropped(self):
        self.http.request.return_value = _gresp({'suggestions': []})
        self.client.get('/api/addresses/autocomplete/?q=gajuwaka&session=<script>')
        self.assertNotIn('sessionToken', self.http.request.call_args.kwargs['json'])

    def test_place_details_structures_indian_address(self):
        self.http.request.return_value = _gresp({
            'id': 'ChIJabc1234567', 'displayName': {'text': 'Apollo Hospitals'},
            'formattedAddress': 'Waltair Main Rd, Ram Nagar, Visakhapatnam, Andhra Pradesh 530002, India',
            'location': {'latitude': 17.7231, 'longitude': 83.3187}, 'types': ['hospital', 'establishment'],
            'addressComponents': [
                {'longText': 'Waltair Main Road', 'types': ['route']},
                {'longText': 'Ram Nagar', 'types': ['sublocality_level_1', 'sublocality', 'political']},
                {'longText': 'Visakhapatnam', 'types': ['locality', 'political']},
                {'longText': 'Visakhapatnam', 'types': ['administrative_area_level_2', 'political']},
                {'longText': 'Andhra Pradesh', 'types': ['administrative_area_level_1', 'political']},
                {'longText': 'India', 'shortText': 'IN', 'types': ['country', 'political']},
                {'longText': '530002', 'types': ['postal_code']},
            ],
        })
        res = self.client.get('/api/addresses/place/?place_id=g:ChIJabc1234567&session=abcDEF123456')
        self.assertEqual(res.status_code, 200, res.data)
        r = res.data['result']
        self.assertEqual(r['title'], 'Apollo Hospitals')
        self.assertEqual(r['area'], 'Waltair Main Road, Ram Nagar')
        self.assertEqual((r['city'], r['state'], r['pincode'], r['country']), ('Visakhapatnam', 'Andhra Pradesh', '530002', 'IN'))
        self.assertTrue(r['serviceable_country'])
        self.assertEqual(self.http.request.call_args.kwargs['params']['sessionToken'], 'abcDEF123456')
        self.assertIn('addressComponents', self.http.request.call_args.kwargs['headers']['X-Goog-FieldMask'])

    def test_reverse_geocode_skips_plus_code_and_borrows_pincode(self):
        self.http.request.return_value = _gresp({'status': 'OK', 'results': [
            {'types': ['plus_code'], 'address_components': [], 'formatted_address': 'PQ7J+2H'},
            {'types': ['street_address'], 'formatted_address': '12, Sector 6, MVP Colony', 'place_id': 'p1',
             'geometry': {'location_type': 'ROOFTOP'},
             'address_components': [
                 {'long_name': '12', 'types': ['street_number']},
                 {'long_name': 'Sector 6', 'types': ['sublocality_level_2']},
                 {'long_name': 'MVP Colony', 'types': ['sublocality_level_1']},
             ]},
            {'types': ['postal_code'], 'address_components': [
                {'long_name': '530017', 'types': ['postal_code']},
                {'long_name': 'Visakhapatnam', 'types': ['locality']},
                {'long_name': 'Andhra Pradesh', 'types': ['administrative_area_level_1']},
            ]},
        ]})
        res = self.client.get('/api/addresses/reverse-geocode/?lat=17.7409&lng=83.3361')
        self.assertEqual(res.status_code, 200, res.data)
        r = res.data['result']
        self.assertEqual((r['area'], r['pincode'], r['city'], r['precision']), ('12, Sector 6, MVP Colony', '530017', 'Visakhapatnam', 'rooftop'))
        self.assertEqual(r['latitude'], 17.7409)

    @mock.patch('accounts.addresses.requests.get')
    def test_denied_key_opens_breaker_and_falls_back_to_osm(self, osm_get):
        self.http.request.return_value = _gresp({'status': 'REQUEST_DENIED', 'error_message': 'API key invalid'})
        osm_get.return_value.raise_for_status.return_value = None
        osm_get.return_value.json.return_value = {
            'lat': '17.74', 'lon': '83.33', 'display_name': 'MVP Colony, Visakhapatnam',
            'address': {'suburb': 'MVP Colony', 'city': 'Visakhapatnam', 'postcode': '530017', 'country_code': 'in'},
        }
        res = self.client.get('/api/addresses/reverse-geocode/?lat=17.7409&lng=83.3361')
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data['result']['provider'], 'osm')
        # Breaker is open: the next lookup doesn't touch Google at all.
        self.client.get('/api/addresses/reverse-geocode/?lat=17.7500&lng=83.3400')
        self.assertEqual(self.http.request.call_count, 1)
        self.assertEqual(osm_get.call_count, 2)

    def test_timeouts_trip_breaker_after_three(self):
        from accounts import google_maps as gm
        self.http.request.side_effect = _requests.Timeout('slow')
        for _ in range(3):
            with self.assertRaises(gm.GoogleMapsError):
                gm.reverse_geocode(17.7, 83.3)
        self.assertFalse(gm.is_enabled())

    def test_pincode_lookup_and_negative_cache(self):
        self.http.request.return_value = _gresp({'status': 'OK', 'results': [{
            'formatted_address': 'Andhra Pradesh 530017, India', 'geometry': {'location': {'lat': 17.74, 'lng': 83.33}},
            'address_components': [
                {'long_name': '530017', 'types': ['postal_code']},
                {'long_name': 'Visakhapatnam', 'types': ['locality']},
                {'long_name': 'Visakhapatnam', 'types': ['administrative_area_level_2']},
                {'long_name': 'Andhra Pradesh', 'types': ['administrative_area_level_1']},
            ]}]})
        res = self.client.get('/api/addresses/pincode/530017/')
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual((res.data['result']['city'], res.data['result']['state']), ('Visakhapatnam', 'Andhra Pradesh'))
        self.assertIn('postal_code:530017|country:IN', self.http.request.call_args.kwargs['params']['components'])

        self.http.request.return_value = _gresp({'status': 'ZERO_RESULTS', 'results': []})
        self.assertEqual(self.client.get('/api/addresses/pincode/999999/').status_code, 404)
        self.assertEqual(self.client.get('/api/addresses/pincode/999999/').status_code, 404)
        self.assertEqual(self.http.request.call_count, 2)  # second miss was cached
        self.assertEqual(self.client.get('/api/addresses/pincode/0123/').status_code, 400)

    def test_requires_auth(self):
        self.assertEqual(APIClient().get('/api/addresses/autocomplete/?q=mvp').status_code, 401)


class OsmAutocompleteFallbackTests(TestCase):
    def setUp(self):
        from django.core.cache import cache
        cache.clear()
        self.user = User.objects.create_user(phone_number='+919876500002', is_phone_verified=True)
        self.client = APIClient()
        self.client.force_authenticate(self.user)

    @mock.patch('accounts.addresses._photon_suggestions', return_value=[])
    @mock.patch('accounts.addresses.requests.get')
    def test_osm_suggestions_carry_coordinates(self, get, _photon):
        get.return_value.raise_for_status.return_value = None
        get.return_value.json.return_value = [{
            'lat': '17.74', 'lon': '83.33', 'osm_type': 'way', 'osm_id': 42, 'display_name': 'MVP Colony, Visakhapatnam, 530017',
            'address': {'suburb': 'MVP Colony', 'city': 'Visakhapatnam', 'postcode': '530017', 'country_code': 'in'},
        }]
        res = self.client.get('/api/addresses/autocomplete/?q=mvp col&lat=17.7&lng=83.3')
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data['provider'], 'osm')
        [s] = res.data['results']
        self.assertEqual((s['place_id'], s['title'], s['subtitle']), ('osm:way42', 'MVP Colony', 'Visakhapatnam, 530017'))
        self.assertEqual(s['matches'], [[0, 3], [4, 7]])
        self.assertEqual(s['place']['pincode'], '530017')
        # Details for that id come from cache, no second provider call.
        res = self.client.get('/api/addresses/place/?place_id=osm:way42')
        self.assertEqual(res.data['result']['city'], 'Visakhapatnam')
        self.assertEqual(get.call_count, 1)

    def test_two_letters_skip_osm(self):
        with mock.patch('accounts.addresses.requests.get') as get:
            res = self.client.get('/api/addresses/autocomplete/?q=mv')
        self.assertEqual(res.data['results'], [])
        get.assert_not_called()


def _osm_response(body):
    r = mock.Mock()
    r.raise_for_status.return_value = None
    r.json.return_value = body
    return r


PHOTON_HITECH = {'type': 'FeatureCollection', 'features': [
    {'properties': {'osm_type': 'N', 'osm_id': 2528181954, 'osm_key': 'railway', 'osm_value': 'stop',
                    'name': 'Hitech City', 'street': 'Hitec - Kukatpally Main Road', 'locality': 'Khanmet',
                    'county': 'Serilingampalle mandal', 'state': 'Telangana', 'postcode': '500081', 'countrycode': 'IN'},
     'geometry': {'type': 'Point', 'coordinates': [78.3852406, 17.469728]}},
    # Same stop mapped twice a few metres apart: collapsed.
    {'properties': {'osm_type': 'N', 'osm_id': 6594683311, 'name': 'Hitech City', 'locality': 'Khanmet',
                    'postcode': '500081', 'countrycode': 'IN'},
     'geometry': {'type': 'Point', 'coordinates': [78.3851526, 17.4696885]}},
    # Outside India: dropped.
    {'properties': {'osm_type': 'N', 'osm_id': 1, 'name': 'Hitech City', 'countrycode': 'PK'},
     'geometry': {'type': 'Point', 'coordinates': [74.3, 31.5]}},
]}


class AddressSearchFallbackTests(TestCase):
    """BUG-002: searching "hitech city" / "gachibowli" must not dead-end in "No matches"."""

    def setUp(self):
        from django.core.cache import cache
        cache.clear()
        cache.set('geo:pin:500081', {'pincode': '500081', 'city': 'Hyderabad', 'district': 'Rangareddy',
                                     'state': 'Telangana', 'latitude': 17.46, 'longitude': 78.38, 'provider': 'osm'})
        self.user = User.objects.create_user(phone_number='+919876500003', is_phone_verified=True)
        self.client = APIClient()
        self.client.force_authenticate(self.user)

    @mock.patch('accounts.addresses.requests.get')
    def test_photon_is_typo_tolerant_first_choice_and_fills_city(self, get):
        get.return_value = _osm_response(PHOTON_HITECH)
        res = self.client.get('/api/addresses/autocomplete/?q=hitech city&lat=17.38&lng=78.48')
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data['provider'], 'osm')
        [s] = res.data['results']
        self.assertEqual((s['place_id'], s['title']), ('osm:node2528181954', 'Hitech City'))
        self.assertEqual((s['place']['city'], s['place']['pincode'], s['place']['state']), ('Hyderabad', '500081', 'Telangana'))
        self.assertEqual(s['matches'], [[0, 6], [7, 11]])
        self.assertIn('photon', get.call_args.args[0])
        self.assertEqual(get.call_count, 1)  # Nominatim not needed

    @mock.patch('accounts.addresses.requests.get')
    def test_photon_down_falls_back_to_nominatim(self, get):
        nominatim = _osm_response([{
            'lat': '17.44', 'lon': '78.35', 'osm_type': 'node', 'osm_id': 7, 'display_name': 'Gachibowli, Hyderabad, 500032',
            'address': {'suburb': 'Gachibowli', 'city': 'Hyderabad', 'postcode': '500032', 'country_code': 'in'},
        }])
        get.side_effect = lambda url, **kw: (_ for _ in ()).throw(_requests.ConnectionError()) if 'photon' in url else nominatim
        res = self.client.get('/api/addresses/autocomplete/?q=gachibowli')
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual([r['title'] for r in res.data['results']], ['Gachibowli'])

    @mock.patch('accounts.addresses.requests.get', side_effect=_requests.ConnectionError())
    def test_all_providers_down_is_503_not_empty(self, _get):
        res = self.client.get('/api/addresses/autocomplete/?q=gachibowli')
        self.assertEqual(res.status_code, 503)

    @override_settings(GOOGLE_MAPS_API_KEY='test-gmaps-key')
    @mock.patch('accounts.addresses.requests.get')
    @mock.patch('accounts.google_maps._http')
    def test_google_with_no_match_falls_through_to_osm(self, http, get):
        http.return_value.request.return_value = _gresp({'suggestions': []})
        get.return_value = _osm_response(PHOTON_HITECH)
        res = self.client.get('/api/addresses/autocomplete/?q=hitech city')
        self.assertEqual(res.data['provider'], 'osm')
        self.assertEqual(len(res.data['results']), 1)

    @mock.patch('accounts.addresses.requests.get')
    def test_empty_answer_is_only_cached_briefly(self, get):
        from accounts import addresses
        get.return_value = _osm_response({'features': []})
        with mock.patch.object(addresses.cache, 'set', wraps=addresses.cache.set) as cache_set:
            self.client.get('/api/addresses/autocomplete/?q=zzqx nowhere')
        ttl = [c.args[2] for c in cache_set.call_args_list if c.args[0].startswith('geo:ac:')]
        self.assertEqual(ttl, [addresses.SUGGEST_MISS_TTL])


class MinorGuardianProfileTests(TestCase):
    """BUG-008: an under-18 patient can't finish their profile without a parent / guardian."""

    def setUp(self):
        self.user = User.objects.create_user(phone_number='+919876500004', is_phone_verified=True)
        self.client = APIClient()
        self.client.force_authenticate(self.user)
        today = timezone.localdate()
        self.minor_dob = today.replace(year=today.year - 15).isoformat()
        self.adult_dob = today.replace(year=today.year - 30).isoformat()
        self.base = {'first_name': 'Asha', 'last_name': 'Rao', 'gender': 'FEMALE'}
        self.guardian = {
            'guardian_name': '  Ravi   Rao ', 'guardian_relationship': 'PARENT',
            'guardian_phone': '98765 43210', 'guardian_consent': True,
        }

    def test_minor_without_guardian_is_rejected(self):
        res = self.client.patch('/api/profile/', {**self.base, 'date_of_birth': self.minor_dob}, format='json')
        self.assertEqual(res.status_code, 400)
        self.assertEqual(
            set(res.data['errors']),
            {'guardian_name', 'guardian_relationship', 'guardian_phone', 'guardian_consent'},
        )
        self.user.refresh_from_db()
        self.assertIsNone(self.user.date_of_birth)

    def test_minor_needs_explicit_consent(self):
        body = {**self.base, 'date_of_birth': self.minor_dob, **self.guardian, 'guardian_consent': False}
        res = self.client.patch('/api/profile/', body, format='json')
        self.assertEqual(res.status_code, 400)
        self.assertEqual(list(res.data['errors']), ['guardian_consent'])

    def test_minor_with_guardian_is_saved_normalised(self):
        res = self.client.patch('/api/profile/', {**self.base, 'date_of_birth': self.minor_dob, **self.guardian}, format='json')
        self.assertEqual(res.status_code, 200, res.data)
        u = res.data['user']
        self.assertTrue(u['is_minor'])
        self.assertEqual((u['guardian_name'], u['guardian_phone']), ('Ravi Rao', '+919876543210'))
        self.assertIsNotNone(u['guardian_consent_at'])
        # Later partial edits keep working: consent is already on file.
        res = self.client.patch('/api/profile/', {'email': 'asha@example.com'}, format='json')
        self.assertEqual(res.status_code, 200, res.data)
        # …but can't strip the guardian away.
        res = self.client.patch('/api/profile/', {'guardian_name': ''}, format='json')
        self.assertEqual(res.status_code, 400)

    def test_bad_guardian_phone(self):
        body = {**self.base, 'date_of_birth': self.minor_dob, **self.guardian, 'guardian_phone': '12345'}
        res = self.client.patch('/api/profile/', body, format='json')
        self.assertEqual(res.status_code, 400)
        self.assertIn('guardian_phone', res.data['errors'])

    def test_adult_needs_no_guardian_and_future_dob_rejected(self):
        res = self.client.patch('/api/profile/', {**self.base, 'date_of_birth': self.adult_dob}, format='json')
        self.assertEqual(res.status_code, 200, res.data)
        self.assertFalse(res.data['user']['is_minor'])
        future = (timezone.localdate() + timedelta(days=2)).isoformat()
        res = self.client.patch('/api/profile/', {'date_of_birth': future}, format='json')
        self.assertEqual(res.status_code, 400)
        self.assertIn('date_of_birth', res.data['errors'])


class FamilyMemberQuickEditTests(TestCase):
    """BUG-019/025: the booking flow edits a patient's name / DOB / gender with a PATCH."""

    def setUp(self):
        from .models import FamilyMember
        self.user = User.objects.create_user(phone_number='+919876500005', is_phone_verified=True)
        self.client = APIClient()
        self.client.force_authenticate(self.user)
        self.member = FamilyMember.objects.create(
            user=self.user, name='Ravi', relationship='SPOUSE', gender='MALE',
            date_of_birth='1990-01-01', contact_number='+919876543299', is_phone_verified=True,
        )

    def test_patch_name_dob_gender_keeps_verified_phone(self):
        res = self.client.patch(f'/api/family-members/{self.member.id}/',
                                {'name': 'Ravi Kumar', 'date_of_birth': '1991-02-03', 'gender': 'MALE'}, format='json')
        self.assertEqual(res.status_code, 200, res.data)
        self.member.refresh_from_db()
        self.assertEqual((self.member.name, str(self.member.date_of_birth)), ('Ravi Kumar', '1991-02-03'))
        self.assertEqual(self.member.contact_number, '+919876543299')
        self.assertTrue(self.member.is_phone_verified)

    def test_other_users_member_is_not_editable(self):
        other = User.objects.create_user(phone_number='+919876500006', is_phone_verified=True)
        c = APIClient(); c.force_authenticate(other)
        res = c.patch(f'/api/family-members/{self.member.id}/', {'name': 'Hacked'}, format='json')
        self.assertIn(res.status_code, (403, 404))


class PersonNameRuleTests(TestCase):
    """Full name: letters only (any script), at least 3 letters across first + last name."""

    def setUp(self):
        self.client = APIClient()
        self.user = User.objects.create_user(
            phone_number='+919876500002', first_name='Ravi', last_name='Teja',
            gender='MALE', date_of_birth='1990-01-01', is_phone_verified=True,
        )
        self.client.force_authenticate(user=self.user)

    def test_name_helper(self):
        from accounts.names import name_error
        self.assertIsNone(name_error('Ravi'))
        self.assertIsNone(name_error('राम'))            # Devanagari with combining marks
        self.assertIsNone(name_error("D'Souza"))
        self.assertIsNone(name_error('Al'.ljust(2) + ' B'))  # "Al B" → 3 letters
        self.assertEqual(name_error('Al'), 'Name must be at least 3 characters.')
        self.assertEqual(name_error('A .'), 'Name must be at least 3 characters.')
        self.assertIsNotNone(name_error('R2D2'))
        self.assertIsNotNone(name_error('-Ravi'))
        self.assertIsNotNone(name_error('   '))

    def test_profile_rejects_two_letter_name(self):
        res = self.client.patch('/api/profile/', {'first_name': 'Al', 'last_name': ''}, format='json')
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('at least 3', str(res.data))
        self.user.refresh_from_db()
        self.assertEqual(self.user.first_name, 'Ravi')

    def test_profile_counts_first_and_last_together(self):
        res = self.client.patch('/api/profile/', {'first_name': 'Al', 'last_name': 'B'}, format='json')
        self.assertEqual(res.status_code, status.HTTP_200_OK, res.data)
        self.user.refresh_from_db()
        self.assertEqual((self.user.first_name, self.user.last_name), ('Al', 'B'))

    def test_profile_accepts_indic_name_and_tidies_spaces(self):
        res = self.client.patch('/api/profile/', {'first_name': '  राम  ', 'last_name': 'कुमार'}, format='json')
        self.assertEqual(res.status_code, status.HTTP_200_OK, res.data)
        self.user.refresh_from_db()
        self.assertEqual(self.user.first_name, 'राम')

    def test_profile_rejects_digits(self):
        res = self.client.patch('/api/profile/', {'first_name': 'Ravi2'}, format='json')
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)

    def test_register_send_otp_rejects_short_name(self):
        res = APIClient().post('/api/register/send-otp/', {'phone_number': '+919999977777', 'first_name': 'Jo', 'role': 'PATIENT'}, format='json')
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('at least 3', str(res.data))


class HealthCardReadingRangeTests(TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        from accounts.models import ensure_health_card_tables
        ensure_health_card_tables()

    def setUp(self):
        self.client = APIClient()
        self.user = User.objects.create_user(
            phone_number='+919876500003', first_name='Sita', last_name='Devi',
            gender='FEMALE', date_of_birth='1985-03-03', is_phone_verified=True,
        )
        self.client.force_authenticate(user=self.user)

    def post(self, path, body):
        return self.client.post(f'/api/health-card/{path}/', body, format='json')

    def test_vitals_ranges(self):
        self.assertEqual(self.post('vitals', {'bp_systolic': 120, 'bp_diastolic': 80, 'heart_rate': 72}).status_code, 200)
        for bad in ({'heart_rate': -5}, {'heart_rate': 900}, {'spo2': 101}, {'temperature_f': 37},
                    {'bp_systolic': 120}, {'bp_systolic': 80, 'bp_diastolic': 120}, {}):
            with self.subTest(bad=bad):
                self.assertEqual(self.post('vitals', bad).status_code, 400)

    def test_body_activity_sleep_ranges(self):
        self.assertEqual(self.post('body-metrics', {'height_cm': 160, 'weight_kg': 55}).status_code, 200)
        self.assertEqual(self.post('body-metrics', {'height_cm': -160}).status_code, 400)
        self.assertEqual(self.post('body-metrics', {}).status_code, 400)
        self.assertEqual(self.post('activity', {'daily_steps': -1}).status_code, 400)
        self.assertEqual(self.post('sleep', {'sleep_hours': 30, 'sleep_quality': 'GOOD'}).status_code, 400)


class HealthCardLoggingRulesTests(TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        from accounts.models import ensure_health_card_tables
        ensure_health_card_tables()

    def make(self, dob, phone):
        user = User.objects.create_user(phone_number=phone, first_name='Kiran', last_name='Rao',
                                        gender='MALE', date_of_birth=dob, is_phone_verified=True)
        client = APIClient()
        client.force_authenticate(user=user)
        return user, client

    def test_adult_height_bounds(self):
        _, c = self.make('1990-01-01', '+919876500011')
        res = c.post('/api/health-card/body-metrics/', {'height_cm': 40, 'weight_kg': 60}, format='json')
        self.assertEqual(res.status_code, 400)
        self.assertIn('height_cm', res.data['errors'])
        self.assertEqual(c.post('/api/health-card/body-metrics/', {'height_cm': 170, 'weight_kg': 60}, format='json').status_code, 200)

    def test_infant_accepts_small_values(self):
        from datetime import date, timedelta
        dob = (date.today() - timedelta(days=90)).isoformat()
        _, c = self.make(dob, '+919876500012')
        res = c.post('/api/health-card/body-metrics/', {'height_cm': 58, 'weight_kg': 5.4}, format='json')
        self.assertEqual(res.status_code, 200, res.data)

    def test_impossible_combination_rejected(self):
        _, c = self.make('1990-01-01', '+919876500013')
        res = c.post('/api/health-card/body-metrics/', {'height_cm': 100, 'weight_kg': 300}, format='json')
        self.assertEqual(res.status_code, 400)
        self.assertIn('weight_kg', res.data['errors'])

    def test_sleep_quality_poor_alias_and_saved(self):
        _, c = self.make('1990-01-01', '+919876500014')
        res = c.post('/api/health-card/sleep/', {'sleep_hours': 7.5, 'sleep_quality': 'poor'}, format='json')
        self.assertEqual(res.status_code, 200, res.data)
        card = c.get('/api/health-card/').data
        sleep = (card.get('health_card') or card.get('data') or card)['sleep_tracking']
        self.assertEqual((sleep['duration_hours'], sleep['quality']), (7.5, 'RESTLESS'))

    def test_double_submit_logs_once(self):
        from accounts.models import HealthMetricHistory
        user, c = self.make('1990-01-01', '+919876500015')
        for _ in range(2):
            self.assertEqual(c.post('/api/health-card/sleep/', {'sleep_hours': 8, 'sleep_quality': 'GOOD'}, format='json').status_code, 200)
        self.assertEqual(HealthMetricHistory.objects.filter(user=user, metric_name='sleep_hours').count(), 1)

    def test_bmi_and_bmr_in_card_after_body_save(self):
        _, c = self.make('1990-01-01', '+919876500016')
        c.post('/api/health-card/body-metrics/', {'height_cm': 170, 'weight_kg': 65}, format='json')
        card = c.get('/api/health-card/').data
        body = (card.get('health_card') or card.get('data') or card)['body_metrics']
        self.assertEqual(body['bmi']['value'], 22.5)
        self.assertTrue(body['bmr']['value'])


class SlotTimingTests(TestCase):
    def test_started_slot_hidden_and_rejected(self):
        from datetime import datetime, timedelta
        from partners.models import DiagnosticPartner, PartnerSlot, business_tz
        from bookings.services import _resolve_slot, WorkflowError
        owner = User.objects.create_user(phone_number='+919876500020', is_phone_verified=True)
        partner = DiagnosticPartner.objects.create(user=owner, centre_name='C', license_number='L1', contact_person='x',
                                                   contact_phone='+919876500020', address_line='a', city='Anakapalli',
                                                   state='AP', pincode='531001', status='ACTIVE')
        now = datetime.now(business_tz())
        soon = (now + timedelta(minutes=10)).replace(second=0, microsecond=0)
        later = (now + timedelta(hours=3)).replace(second=0, microsecond=0)
        past = PartnerSlot.objects.create(partner=partner, date=soon.date(), start_time=soon.time(),
                                          end_time=(soon + timedelta(hours=1)).time(), max_capacity=5)
        ok = PartnerSlot.objects.create(partner=partner, date=later.date(), start_time=later.time(),
                                        end_time=(later + timedelta(hours=1)).time(), max_capacity=5)
        self.assertTrue(past.has_started)
        self.assertFalse(ok.has_started)
        with self.assertRaises(Exception) as ctx:
            _resolve_slot(partner, past.id)
        self.assertEqual(getattr(ctx.exception, 'code', None), 'slot_past')
        self.assertEqual(_resolve_slot(partner, ok.id).id, ok.id)
        res = APIClient().get(f'/api/partners/{partner.id}/slots/?date={soon.date()}')
        self.assertNotIn(past.id, [s['id'] for s in res.data['slots']])


class BodyMetricsAccuracyTests(TestCase):
    """BUG-071–080: decimals, bad input, BMI/BMR formulas, persistence."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        from accounts.models import ensure_health_card_tables
        ensure_health_card_tables()

    def make(self, dob='1990-06-15', gender='MALE', phone='+919876500041'):
        user = User.objects.create_user(phone_number=phone, first_name='Arun', last_name='Kumar',
                                        gender=gender, date_of_birth=dob, is_phone_verified=True)
        c = APIClient(); c.force_authenticate(user=user)
        return user, c

    def body(self, c):
        d = c.get('/api/health-card/').data
        return (d.get('health_card') or d.get('data') or d)['body_metrics']

    def test_decimals_saved_and_persist(self):
        _, c = self.make()
        res = c.post('/api/health-card/body-metrics/', {'height_cm': 165.5, 'weight_kg': 60.5}, format='json')
        self.assertEqual(res.status_code, 200, res.data)
        b = self.body(c)  # fresh GET = what a page refresh sees
        self.assertEqual((b['height']['value'], b['weight']['value']), (165.5, 60.5))
        self.assertEqual(b['bmi']['value'], round(60.5 / 1.655 ** 2, 1))  # 22.1

    def test_letters_symbols_negative_rejected(self):
        _, c = self.make()
        for bad in ({'height_cm': 'abc', 'weight_kg': 60}, {'height_cm': 170, 'weight_kg': '6@'},
                    {'height_cm': -170, 'weight_kg': 60}, {'height_cm': 170, 'weight_kg': -60}):
            with self.subTest(bad=bad):
                self.assertEqual(c.post('/api/health-card/body-metrics/', bad, format='json').status_code, 400)
        self.assertIsNone(self.body(c)['height']['value'] or None)

    def test_bmr_mifflin_adult(self):
        user, c = self.make(gender='FEMALE', phone='+919876500042')
        c.post('/api/health-card/body-metrics/', {'height_cm': 160, 'weight_kg': 55}, format='json')
        age = user.get_age()
        self.assertEqual(self.body(c)['bmr']['value'], round(10 * 55 + 6.25 * 160 - 5 * age - 161))

    def test_bmi_band_edge(self):
        _, c = self.make(phone='+919876500043')
        # 72.1 kg at 170 cm → BMI 24.948…: Normal (old code said Overweight).
        c.post('/api/health-card/body-metrics/', {'height_cm': 170, 'weight_kg': 72.1}, format='json')
        self.assertEqual(self.body(c)['bmi']['category'], 'Normal')

    def test_child_uses_schofield_and_no_adult_band(self):
        from datetime import date
        dob = date(date.today().year - 7, 1, 1).isoformat()
        user, c = self.make(dob=dob, phone='+919876500044')
        c.post('/api/health-card/body-metrics/', {'height_cm': 120, 'weight_kg': 22}, format='json')
        b = self.body(c)
        self.assertEqual(b['bmr']['value'], round(19.59 * 22 + 130.3 * 1.2 + 414.9))
        self.assertEqual(b['bmi']['category'], 'Check growth chart')
