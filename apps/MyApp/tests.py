from django.core import mail
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from .auth_utils import AUTHORIZED_DEVELOPER_EMAIL, generate_and_send_developer_otp, verify_developer_otp
from .models import WebsiteGalleryCategory, WebsiteGalleryItem


class PublicGalleryCategoryVisibilityTests(TestCase):
    def setUp(self):
        self.client = Client()
        self.cat_campus = WebsiteGalleryCategory.objects.create(
            name='Campus Infrastructure',
            slug='campus-infrastructure',
            sort_order=1,
            is_active=True,
        )
        self.cat_toppers = WebsiteGalleryCategory.objects.create(
            name='Topper Felicitation',
            slug='topper-felicitation',
            sort_order=2,
            is_active=True,
        )
        self.cat_workshops = WebsiteGalleryCategory.objects.create(
            name='Workshops & Seminars 123',
            slug='workshops-seminars-123',
            sort_order=3,
            is_active=True,
        )
        self.cat_indoor = WebsiteGalleryCategory.objects.create(
            name='Indoor',
            slug='indoor',
            sort_order=4,
            is_active=True,
        )

    def test_photo_gallery_hides_categories_without_active_photos(self):
        WebsiteGalleryItem.objects.create(
            title='Sports Ground',
            media_type='IMAGE',
            category=self.cat_campus.name,
            category_ref=self.cat_campus,
            file_url='/media/website/gallery/photos/sports.png',
            is_active=True,
        )
        # Inactive photo in Topper Felicitation should not make category visible
        WebsiteGalleryItem.objects.create(
            title='Hidden Topper Photo',
            media_type='IMAGE',
            category=self.cat_toppers.name,
            category_ref=self.cat_toppers,
            file_url='/media/website/gallery/photos/hidden.png',
            is_active=False,
        )
        # Video in Workshops & Seminars 123 should not make it visible in Photo Gallery
        WebsiteGalleryItem.objects.create(
            title='Seminar Video',
            media_type='VIDEO',
            category=self.cat_workshops.name,
            category_ref=self.cat_workshops,
            file_url='https://www.youtube.com/watch?v=dQw4w9WgXcQ',
            is_active=True,
        )

        resp = self.client.get(reverse('public_photo_gallery'))
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode('utf-8')

        self.assertIn('Campus Infrastructure', html)
        self.assertIn('Sports Ground', html)
        self.assertNotIn('Topper Felicitation', html)
        self.assertNotIn('Workshops &amp; Seminars 123', html)
        self.assertNotIn('Workshops & Seminars 123', html)
        self.assertNotIn('Indoor', html)
        self.assertNotIn('0 Photos', html)
        self.assertNotIn('images.unsplash.com', html)

        sections = resp.context['category_sections']
        self.assertEqual([s['slug'] for s in sections], ['campus-infrastructure'])
        self.assertEqual(resp.context['total_photos_count'], 1)

    def test_photo_gallery_empty_state_when_no_photos_exist(self):
        resp = self.client.get(reverse('public_photo_gallery'))
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode('utf-8')

        self.assertEqual(resp.context['category_sections'], [])
        self.assertEqual(resp.context['total_photos_count'], 0)
        self.assertIn('Campus Photo Gallery Coming Soon', html)
        self.assertNotIn('Campus Infrastructure', html)
        self.assertNotIn('Topper Felicitation', html)
        self.assertNotIn('images.unsplash.com', html)

    def test_video_gallery_hides_category_filters_without_active_videos(self):
        WebsiteGalleryItem.objects.create(
            title='Campus Tour Video',
            media_type='VIDEO',
            category=self.cat_campus.name,
            category_ref=self.cat_campus,
            file_url='https://www.youtube.com/watch?v=Yqb1Ks886fE',
            is_active=True,
        )
        # Photo in Topper Felicitation should not expose Topper Felicitation in Video Gallery filters
        WebsiteGalleryItem.objects.create(
            title='Topper Photo',
            media_type='IMAGE',
            category=self.cat_toppers.name,
            category_ref=self.cat_toppers,
            file_url='/media/website/gallery/photos/topper.png',
            is_active=True,
        )
        # Inactive video in Indoor should not expose Indoor in Video Gallery filters
        WebsiteGalleryItem.objects.create(
            title='Hidden Indoor Video',
            media_type='VIDEO',
            category=self.cat_indoor.name,
            category_ref=self.cat_indoor,
            file_url='https://www.youtube.com/watch?v=Yqb1Ks886fE',
            is_active=False,
        )

        resp = self.client.get(reverse('public_video_gallery'))
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode('utf-8')

        visible_slugs = [c['slug'] for c in resp.context['gallery_categories']]
        self.assertEqual(visible_slugs, ['campus-infrastructure'])
        self.assertIn('data-video-filter="campus-infrastructure"', html)
        self.assertNotIn('data-video-filter="topper-felicitation"', html)
        self.assertNotIn('data-video-filter="workshops-seminars-123"', html)
        self.assertNotIn('data-video-filter="indoor"', html)

    def test_video_gallery_hides_all_category_filters_when_no_videos_exist(self):
        resp = self.client.get(reverse('public_video_gallery'))
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode('utf-8')

        self.assertEqual(resp.context['gallery_categories'], [])
        self.assertNotIn('data-video-filter="campus-infrastructure"', html)
        self.assertNotIn('data-video-filter="topper-felicitation"', html)
        self.assertNotIn('data-video-filter="science-labs-classrooms"', html)
        self.assertNotIn('data-video-filter="workshops-seminars"', html)

    def test_legacy_unlinked_items_still_match_category_by_name_or_slug(self):
        WebsiteGalleryItem.objects.create(
            title='Legacy Topper Photo',
            media_type='IMAGE',
            category='TOPPERS',
            category_ref=None,
            file_url='/media/website/gallery/photos/legacy_topper.png',
            is_active=True,
        )
        WebsiteGalleryItem.objects.create(
            title='Orphan Photo',
            media_type='IMAGE',
            category='Old Deleted Category',
            category_ref=None,
            file_url='/media/website/gallery/photos/orphan.png',
            is_active=True,
        )

        resp = self.client.get(reverse('public_photo_gallery'))
        self.assertEqual(resp.status_code, 200)
        sections = resp.context['category_sections']
        self.assertEqual([s['slug'] for s in sections], ['topper-felicitation', 'campus-life-highlights'])



class DeveloperOtpEmailTests(TestCase):
    @override_settings(
        EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
        DEFAULT_FROM_EMAIL='"Sutawane Software Support" <prameshwar4378@gmail.com>',
    )
    def test_generate_and_send_developer_otp_uses_settings_and_dispatches_email(self):
        success, code, msg = generate_and_send_developer_otp(AUTHORIZED_DEVELOPER_EMAIL)
        self.assertTrue(success, msg)
        self.assertEqual(len(code), 6)
        self.assertEqual(len(mail.outbox), 1)
        sent = mail.outbox[0]
        self.assertEqual(sent.to, [AUTHORIZED_DEVELOPER_EMAIL.lower()])
        self.assertEqual(sent.from_email, '"Sutawane Software Support" <prameshwar4378@gmail.com>')
        self.assertIn(code, sent.body)

    @override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
    def test_api_developer_send_otp_endpoint_succeeds(self):
        ch_resp = self.client.get(reverse('api_captcha_challenge') + '?scope=dev_otp')
        self.assertEqual(ch_resp.status_code, 200)
        token = ch_resp.json()['captcha']['token']
        answer = _solve_captcha_for_test(token)

        resp = self.client.post(
            reverse('api_developer_send_otp'),
            data={
                'email': AUTHORIZED_DEVELOPER_EMAIL,
                'captcha_token': token,
                'captcha_answer': answer,
                'website_hp': '',
            },
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 200)
        payload = resp.json()
        self.assertTrue(payload['success'], payload)
        self.assertEqual(len(mail.outbox), 1)

    @override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
    def test_verify_developer_otp_has_no_attempt_limit_or_remaining_count(self):
        success, code, _ = generate_and_send_developer_otp(AUTHORIZED_DEVELOPER_EMAIL)
        self.assertTrue(success)

        wrong_code = '000000' if code != '000000' else '111111'
        for _ in range(7):
            ok, msg = verify_developer_otp(AUTHORIZED_DEVELOPER_EMAIL, wrong_code)
            self.assertFalse(ok)
            self.assertNotIn('attempt', msg.lower())
            self.assertNotIn('remaining', msg.lower())

        ok, msg = verify_developer_otp(AUTHORIZED_DEVELOPER_EMAIL, code)
        self.assertTrue(ok, msg)


class LoginShowcaseContentTests(TestCase):
    def test_login_page_displays_only_actual_software_features(self):
        resp = self.client.get(reverse('login'))
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode('utf-8')

        self.assertIn('Fee Collection, Installments', html)
        self.assertIn('Student Admissions', html)
        self.assertIn('WhatsApp Alerts, Reports', html)
        self.assertIn('One-Click Backup &amp; Restore', html)

        self.assertNotIn('biometric attendance', html)
        self.assertNotIn('Automated Daily DPPs', html)
        self.assertNotIn('Parent SMS', html)
        self.assertNotIn('Omkar Patil', html)
        self.assertNotIn('10,000+ Alumni', html)
        self.assertNotIn('attendance syncing', html)



class SettingsSeparationTests(TestCase):
    def test_default_settings_loads_development_sqlite(self):
        from django.conf import settings as active_settings

        self.assertEqual(active_settings.ENVIRONMENT, 'development')
        self.assertEqual(active_settings.DATABASES['default']['ENGINE'], 'django.db.backends.sqlite3')
        self.assertFalse(active_settings.SECURE_SSL_REDIRECT)
        self.assertEqual(active_settings.BASE_DIR.name, 'Django')

    def test_production_settings_requires_secret_and_db_password_and_configures_postgres(self):
        import json
        import os
        import subprocess
        import sys
        from django.conf import settings as active_settings

        base_dir = str(active_settings.BASE_DIR)

        # 1. Fails fast when DB_PASSWORD is missing
        env_missing = os.environ.copy()
        env_missing.update({
            'DJANGO_ENV': 'production',
            'DJANGO_SETTINGS_MODULE': 'SUTAWANE_EDUCATION.settings.production',
            'DJANGO_SECRET_KEY': 'test-prod-secret-key-xyz-999',
            'DB_PASSWORD': '',
        })
        res_fail = subprocess.run(
            [sys.executable, '-c', 'import SUTAWANE_EDUCATION.settings.production'],
            cwd=base_dir,
            env=env_missing,
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(res_fail.returncode, 0)
        self.assertIn('DB_PASSWORD', res_fail.stderr)

        # 2. Loads PostgreSQL & production hardening when required env vars are provided
        env_prod = os.environ.copy()
        env_prod.update({
            'DJANGO_ENV': 'production',
            'DJANGO_SETTINGS_MODULE': 'SUTAWANE_EDUCATION.settings',
            'DJANGO_DEBUG': 'False',
            'DJANGO_SECRET_KEY': 'test-prod-secret-key-xyz-999',
            'DB_NAME': 'sutawane_db',
            'DB_USER': 'sutawane_user',
            'DB_PASSWORD': 'test-db-password-123',
            'DB_HOST': '127.0.0.1',
            'DB_PORT': '5432',
            'DJANGO_SECURE_SSL': 'True',
            'DJANGO_ALLOWED_HOSTS': 'portal.sutawanegroup.com,173.249.33.152',
            'DJANGO_CSRF_TRUSTED_ORIGINS': 'https://portal.sutawanegroup.com',
        })
        probe_code = (
            'import json, SUTAWANE_EDUCATION.settings as settings; '
            'print(json.dumps({'
            '"env": settings.ENVIRONMENT, '
            '"debug": settings.DEBUG, '
            '"engine": settings.DATABASES["default"]["ENGINE"], '
            '"name": settings.DATABASES["default"]["NAME"], '
            '"user": settings.DATABASES["default"]["USER"], '
            '"health": settings.DATABASES["default"].get("CONN_HEALTH_CHECKS"), '
            '"ssl_redirect": settings.SECURE_SSL_REDIRECT, '
            '"session_secure": settings.SESSION_COOKIE_SECURE, '
            '"csrf_secure": settings.CSRF_COOKIE_SECURE, '
            '"hsts": settings.SECURE_HSTS_SECONDS, '
            '"hosts": settings.ALLOWED_HOSTS, '
            '"origins": settings.CSRF_TRUSTED_ORIGINS, '
            '"cache_backend": settings.CACHES["default"]["BACKEND"], '
            '"base_dir_name": settings.BASE_DIR.name'
            '}))'
        )
        res_ok = subprocess.run(
            [sys.executable, '-c', probe_code],
            cwd=base_dir,
            env=env_prod,
            capture_output=True,
            text=True,
        )
        self.assertEqual(res_ok.returncode, 0, res_ok.stderr)
        data = json.loads(res_ok.stdout.strip())
        self.assertEqual(data['env'], 'production')
        self.assertFalse(data['debug'])
        self.assertEqual(data['engine'], 'django.db.backends.postgresql')
        self.assertEqual(data['name'], 'sutawane_db')
        self.assertEqual(data['user'], 'sutawane_user')
        self.assertTrue(data['health'])
        self.assertTrue(data['ssl_redirect'])
        self.assertTrue(data['session_secure'])
        self.assertTrue(data['csrf_secure'])
        self.assertEqual(data['hsts'], 31536000)
        self.assertEqual(data['hosts'], ['portal.sutawanegroup.com', '173.249.33.152'])
        self.assertEqual(data['origins'], ['https://portal.sutawanegroup.com'])
        self.assertIn('DatabaseCache', data['cache_backend'])
        self.assertEqual(data['base_dir_name'], 'Django')

    def test_database_cache_table_is_created_and_usable(self):
        from django.core.cache.backends.db import DatabaseCache

        db_cache = DatabaseCache(
            'sutawane_cache_table',
            {'TIMEOUT': 60, 'KEY_PREFIX': 'test_dbcache'},
        )
        db_cache.set('phase1_probe_key', {'ok': True}, 30)
        self.assertEqual(db_cache.get('phase1_probe_key'), {'ok': True})
        db_cache.delete('phase1_probe_key')


class Phase2SecurityHardeningTests(TestCase):
    def setUp(self):
        from .auth_utils import hash_password
        from .models import Branch, RolePermission, SystemSetting, User

        self.branch = Branch.objects.create(name='Main Branch', code='MAIN', is_active=True)
        owner_hash, owner_salt = hash_password('owner1234')
        self.owner = User.objects.create(
            username='owner_admin',
            name='Class Owner',
            password=owner_hash,
            salt=owner_salt,
            role='CLASS_OWNER',
            is_active=True,
        )
        bm_hash, bm_salt = hash_password('manager1234')
        self.bm = User.objects.create(
            username='bm_user',
            name='Branch Manager',
            password=bm_hash,
            salt=bm_salt,
            role='BRANCH_MANAGER',
            branch=self.branch,
            is_active=True,
        )
        RolePermission.objects.create(
            role='BRANCH_MANAGER',
            can_access_settings=False,
            can_access_backup=False,
        )
        SystemSetting.objects.update_or_create(
            key='whatsapp_meta_access_token',
            defaults={'value': 'SECRET_META_TOKEN_12345'},
        )
        SystemSetting.objects.update_or_create(
            key='whatsapp_meta_webhook_token',
            defaults={'value': 'VERIFY_SECRET_999'},
        )

    def test_anonymous_public_page_does_not_impersonate_owner_or_leak_secrets(self):
        from django.contrib.sessions.models import Session

        before_sessions = Session.objects.count()
        resp = self.client.get('/')
        self.assertEqual(resp.status_code, 200)
        self.assertIsNone(resp.context['current_user'])
        self.assertFalse(resp.context['is_class_owner'])
        self.assertFalse(resp.context['is_user_authenticated'])
        self.assertNotIn('whatsapp_meta_access_token', resp.context['institute_settings'])
        self.assertNotIn('SECRET_META_TOKEN_12345', resp.content.decode('utf-8'))
        self.assertEqual(Session.objects.count(), before_sessions)

    def test_whatsapp_admin_routes_require_auth_and_webhook_is_reachable(self):
        self.assertEqual(self.client.get('/api/settings/whatsapp-status/').status_code, 401)
        self.assertEqual(self.client.get('/api/settings/whatsapp-qr/').status_code, 401)
        self.assertEqual(self.client.post('/api/settings/whatsapp-action/', {'action': 'logout'}).status_code, 401)
        self.assertEqual(self.client.get('/api/settings/').status_code, 401)

        # Webhook verification reaches view rather than redirecting to /login/
        bad = self.client.get('/api/whatsapp/webhook/?hub.mode=subscribe&hub.verify_token=WRONG&hub.challenge=12345')
        self.assertEqual(bad.status_code, 403)
        good = self.client.get('/api/whatsapp/webhook/?hub.mode=subscribe&hub.verify_token=VERIFY_SECRET_999&hub.challenge=12345')
        self.assertEqual(good.status_code, 200)
        self.assertEqual(good.content.decode('utf-8'), '12345')

    @override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
    def test_otp_not_stored_plaintext_and_branch_manager_blocked_from_api_settings(self):
        from .auth_utils import AUTHORIZED_DEVELOPER_EMAIL, generate_and_send_developer_otp
        from .models import SystemSetting

        ok, code, _ = generate_and_send_developer_otp(AUTHORIZED_DEVELOPER_EMAIL)
        self.assertTrue(ok)
        otp_setting = SystemSetting.objects.get(key=f'dev_otp_{AUTHORIZED_DEVELOPER_EMAIL}')
        self.assertNotIn(code, otp_setting.value)

        session = self.client.session
        session['user_id'] = str(self.bm.id)
        session.save()

        self.assertEqual(self.client.get('/api/settings/').status_code, 403)

    def test_owner_cannot_create_developer_or_hijack_license_via_api_settings(self):
        from .models import SystemSetting, User

        session = self.client.session
        session['user_id'] = str(self.owner.id)
        session.save()

        resp = self.client.post('/settings/?tab=roles', {
            'action': 'create_user',
            'name': 'Fake Dev',
            'username': 'fakedev',
            'password': 'password123',
            'role': 'DEVELOPER',
        })
        self.assertEqual(resp.status_code, 302)
        self.assertFalse(User.objects.filter(username='fakedev').exists())

        api_resp = self.client.post('/api/settings/', {
            'license_is_active': 'false',
            'whatsapp_credits_balance': '999999',
        }, content_type='application/json')
        self.assertEqual(api_resp.status_code, 200)
        self.assertFalse(SystemSetting.objects.filter(key='license_is_active', value='false').exists())
        self.assertFalse(SystemSetting.objects.filter(key='whatsapp_credits_balance', value='999999').exists())

        # GET /api/settings/ excludes secret Meta tokens
        get_resp = self.client.get('/api/settings/')
        self.assertEqual(get_resp.status_code, 200)
        payload = get_resp.json()
        self.assertNotIn('whatsapp_meta_access_token', payload)
        self.assertTrue(payload.get('whatsapp_meta_access_token_configured'))

    def test_malformed_license_date_fails_closed(self):
        from .auth_utils import get_license_status, invalidate_license_cache
        from .models import SystemSetting

        try:
            SystemSetting.objects.update_or_create(key='license_expiry_date', defaults={'value': 'NOT-A-DATE'})
            invalidate_license_cache()
            status_dict = get_license_status(force_refresh=True)
            self.assertTrue(status_dict['isExpired'])
        finally:
            SystemSetting.objects.filter(key='license_expiry_date').delete()
            invalidate_license_cache()



class BackupServiceBackendTests(TestCase):
    def test_sqlite_list_and_snapshot_backup_with_temp_dir(self):
        import tempfile
        from django.test import override_settings
        from .backup_service import create_full_backup_snapshot, list_backups

        with tempfile.TemporaryDirectory() as tmp_backups:
            with override_settings(BACKUPS_DIR=tmp_backups):
                data = list_backups()
                self.assertEqual(data['stats']['databaseEngineLabel'], 'SQLite 3')
                self.assertEqual(data['stats']['backupsCount'], 0)

                snap = create_full_backup_snapshot(label_prefix='test-unit-snap')
                self.assertTrue(snap['fileName'].endswith('.zip'))
                after = list_backups()
                self.assertEqual(after['stats']['backupsCount'], 1)


class Phase3RBACWebhookXSSTests(TestCase):
    def setUp(self):
        from datetime import datetime, timezone as dt_timezone
        from decimal import Decimal
        from django.core.cache import cache
        from .auth_utils import hash_password
        from .models import (
            AcademicSession,
            Branch,
            FeePlan,
            Installment,
            Payment,
            RolePermission,
            Student,
            StudentAdmission,
            SystemSetting,
            User,
        )

        cache.clear()
        self.branch_a = Branch.objects.create(name='Branch A', code='BRA', is_active=True)
        self.branch_b = Branch.objects.create(name='Branch B', code='BRB', is_active=True)
        self.session = AcademicSession.objects.create(
            name='2026-27',
            start_date=datetime(2026, 4, 1, tzinfo=dt_timezone.utc),
            end_date=datetime(2027, 3, 31, tzinfo=dt_timezone.utc),
            is_current=True,
            isActive=True,
        )
        pw_hash, salt = hash_password('Pass@1234')
        self.dev = User.objects.create(
            username='dev3',
            name='Dev User',
            password=pw_hash,
            salt=salt,
            role='DEVELOPER',
            is_active=True,
        )
        self.owner = User.objects.create(
            username='owner3',
            name='Owner User',
            password=pw_hash,
            salt=salt,
            role='CLASS_OWNER',
            is_active=True,
        )
        self.bm_a = User.objects.create(
            username='bm_a',
            name='BM A',
            password=pw_hash,
            salt=salt,
            role='BRANCH_MANAGER',
            branch=self.branch_a,
            is_active=True,
        )
        self.bm_unassigned = User.objects.create(
            username='bm_none',
            name='BM Unassigned',
            password=pw_hash,
            salt=salt,
            role='BRANCH_MANAGER',
            branch=None,
            is_active=True,
        )
        self.perm = RolePermission.objects.create(
            role='BRANCH_MANAGER',
            can_view_students=True,
            can_edit_students=True,
            can_collect_fees=True,
            can_void_receipts=True,
            can_export_reports=False,
            can_access_backup=False,
            can_access_settings=False,
            restricted_to_assigned_branch=True,
        )
        self.student_a = Student.objects.create(
            student_code='ST-A1',
            full_name='Student Alpha',
            parent_phone='9800000001',
        )
        self.adm_a = StudentAdmission.objects.create(
            student=self.student_a,
            branch=self.branch_a,
            session=self.session,
            roll_number='BRA-1',
            standard='11th Science',
            is_active=True,
        )
        self.fp_a = FeePlan.objects.create(
            admission=self.adm_a,
            session=self.session,
            total_fees=Decimal('10000.00'),
            total_discount=Decimal('0.00'),
            net_payable=Decimal('10000.00'),
        )
        self.inst_a = Installment.objects.create(
            fee_plan=self.fp_a,
            installment_no=1,
            label='Term 1',
            due_date=datetime(2026, 6, 1, tzinfo=dt_timezone.utc),
            amount_due=Decimal('10000.00'),
        )
        self.student_b = Student.objects.create(
            student_code='ST-B1',
            full_name='Student Beta',
            parent_phone='9800000002',
        )
        self.adm_b = StudentAdmission.objects.create(
            student=self.student_b,
            branch=self.branch_b,
            session=self.session,
            roll_number='BRB-1',
            standard='12th Science',
            is_active=True,
        )
        self.fp_b = FeePlan.objects.create(
            admission=self.adm_b,
            session=self.session,
            total_fees=Decimal('12000.00'),
            total_discount=Decimal('0.00'),
            net_payable=Decimal('12000.00'),
        )
        self.inst_b = Installment.objects.create(
            fee_plan=self.fp_b,
            installment_no=1,
            label='Term B1',
            due_date=datetime(2026, 6, 1, tzinfo=dt_timezone.utc),
            amount_due=Decimal('12000.00'),
        )
        self.payment_b = Payment.objects.create(
            student=self.student_b,
            branch=self.branch_b,
            session=self.session,
            admission=self.adm_b,
            receipt_number='REC-B-1',
            total_amount=Decimal('2000.00'),
            payment_mode='CASH',
        )
        SystemSetting.objects.update_or_create(key='license_is_active', defaults={'value': 'true'})
        SystemSetting.objects.update_or_create(key='license_expiry_date', defaults={'value': '2030-01-01'})

    def tearDown(self):
        from django.core.cache import cache
        cache.clear()

    def _login_session(self, user):
        session = self.client.session
        session['user_id'] = str(user.id)
        session.save()

    def test_open_redirect_blocked_on_switch_branch_and_receipt_void(self):
        self._login_session(self.owner)
        resp = self.client.get(
            f'/switch-branch/{self.branch_a.id}/',
            HTTP_REFERER='https://evil.example/phish?x=1',
        )
        self.assertEqual(resp.status_code, 302)
        self.assertFalse(resp['Location'].startswith('https://evil.example'))

        void_resp = self.client.post(
            f'/fees/receipts/{self.payment_b.id}/void/',
            {'reversal_reason': 'Duplicate entry', 'next': 'https://evil.example/steal'},
        )
        self.assertEqual(void_resp.status_code, 302)
        self.assertEqual(void_resp['Location'], '/fees/collect/')

    def test_branch_manager_isolated_from_other_branch_and_installment_idor(self):
        self._login_session(self.bm_a)

        # Cannot load Branch B student on fee collection or modal
        fee_page = self.client.get(f'/fees/collect/?student_id={self.student_b.id}')
        self.assertEqual(fee_page.status_code, 200)
        self.assertIsNone(fee_page.context['selected_student'])
        self.assertEqual(self.client.get(f'/fees/collect-modal/{self.student_b.id}/', HTTP_HX_REQUEST='true').status_code, 403)
        non_htmx_modal = self.client.get(f'/fees/collect-modal/{self.student_b.id}/')
        self.assertEqual(non_htmx_modal.status_code, 302)
        self.assertEqual(self.client.get(f'/fees/receipt-modal/{self.payment_b.id}/').status_code, 403)

        # Cannot modify Branch B installment by submitting inst_b ID under student_a (IDOR fix)
        orig_due = self.inst_b.due_date
        self.client.post(f'/students/{self.student_a.id}/', {
            'action': 'update_due_date',
            'installment_id': str(self.inst_b.id),
            'due_date': '2026-12-25',
        })
        self.inst_b.refresh_from_db()
        self.assertEqual(self.inst_b.due_date, orig_due)

    def test_branch_manager_without_assigned_branch_fails_closed(self):
        from .views import is_user_authorized_for_student, is_user_authorized_for_branch

        self.assertFalse(is_user_authorized_for_student(self.bm_unassigned, self.student_a))
        self.assertFalse(is_user_authorized_for_branch(self.bm_unassigned, self.branch_a.id))
        self.assertFalse(is_user_authorized_for_student(None, self.student_a))

    def test_export_and_backup_apis_enforce_permissions(self):
        self._login_session(self.bm_a)
        self.assertEqual(self.client.get('/students/?export=excel').status_code, 403)
        self.assertEqual(self.client.get(f'/students/{self.student_a.id}/statement/pdf/').status_code, 403)
        self.assertEqual(self.client.get('/expenses/?export=pdf').status_code, 403)
        self.assertEqual(self.client.get('/api/backup/').status_code, 403)

    def test_meta_webhook_signature_and_latest_log_update_without_slice_error(self):
        import hashlib
        import hmac
        import json
        from .models import NotificationLog, SystemSetting

        # Missing webhook token must fail closed on both GET and POST
        self.assertEqual(self.client.get('/api/whatsapp/webhook/?hub.mode=subscribe&hub.verify_token=anything').status_code, 403)
        self.assertEqual(self.client.post('/api/whatsapp/webhook/', '{}', content_type='application/json').status_code, 403)

        SystemSetting.objects.update_or_create(key='whatsapp_meta_webhook_token', defaults={'value': 'HOOK_TOK_123'})
        SystemSetting.objects.update_or_create(key='whatsapp_meta_app_secret', defaults={'value': 'APP_SECRET_XYZ'})
        log = NotificationLog.objects.create(
            recipient_mobile='919800000001',
            recipient_name='Parent Alpha',
            message_type='PAYMENT_RECEIPT',
            message_text='Test receipt',
            status='SENT',
        )
        payload_bytes = json.dumps({
            'entry': [{'changes': [{'value': {'statuses': [{
                'status': 'failed',
                'recipient_id': '919800000001',
                'errors': [{'message': 'Undeliverable number'}],
            }]}}]}]
        }).encode('utf-8')

        # Missing or wrong HMAC signature rejected
        bad = self.client.post('/api/whatsapp/webhook/', payload_bytes, content_type='application/json', HTTP_X_HUB_SIGNATURE_256='sha256=deadbeef')
        self.assertEqual(bad.status_code, 403)

        good_sig = 'sha256=' + hmac.new(b'APP_SECRET_XYZ', payload_bytes, hashlib.sha256).hexdigest()
        good = self.client.post('/api/whatsapp/webhook/', payload_bytes, content_type='application/json', HTTP_X_HUB_SIGNATURE_256=good_sig)
        self.assertEqual(good.status_code, 200)
        log.refresh_from_db()
        self.assertEqual(log.status, 'FAILED')
        self.assertIn('Undeliverable number', log.response_payload)

    def test_upload_rejects_svg_and_sanitizes_notification_html(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        from .models import WebsiteNotification

        self._login_session(self.owner)
        svg_file = SimpleUploadedFile('evil.svg', b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>', content_type='image/svg+xml')
        resp = self.client.post('/api/settings/logo/', {'logo': svg_file})
        self.assertEqual(resp.status_code, 400)

        self.client.post('/website-management/', {
            'action': 'add_notification',
            'title': 'Holiday Notice',
            'content': '<p><strong>Holiday</strong> tomorrow</p><script>alert(1)</script><a href="javascript:alert(2)" onclick="evil()">link</a>',
            'is_active': 'on',
        })
        notice = WebsiteNotification.objects.get(title='Holiday Notice')
        self.assertNotIn('<script', notice.content.lower())
        self.assertNotIn('javascript:', notice.content.lower())
        self.assertNotIn('onclick', notice.content.lower())
        self.assertIn('<strong>Holiday</strong>', notice.content)

    @override_settings(DEBUG=False)
    def test_custom_500_handler_redacts_traceback_for_non_developers(self):
        import sys
        from django.test import RequestFactory
        from .views import custom_500_handler

        rf = RequestFactory()
        req = rf.get('/boom/')
        req.current_user = self.owner
        try:
            raise RuntimeError('Sensitive SQLite internal string secret=123')
        except RuntimeError:
            resp = custom_500_handler(req)
            self.assertEqual(resp.status_code, 500)
            self.assertNotIn(b'Sensitive SQLite internal string', resp.content)
            req.current_user = self.dev
            dev_resp = custom_500_handler(req)
            self.assertEqual(dev_resp.status_code, 500)
            self.assertIn(b'Sensitive SQLite internal string', dev_resp.content)

    def test_post_only_logout_and_toggle_sidebar(self):
        self._login_session(self.owner)
        self.assertEqual(self.client.get('/logout/').status_code, 405)
        self.assertEqual(self.client.get('/toggle-sidebar/').status_code, 405)

        toggle = self.client.post('/toggle-sidebar/')
        self.assertEqual(toggle.status_code, 200)
        self.assertTrue(toggle.json()['is_collapsed'])

        out = self.client.post('/logout/')
        self.assertEqual(out.status_code, 302)
        self.assertNotIn('user_id', self.client.session)


class Phase4AtomicityValidationBackupTests(TestCase):
    def setUp(self):
        from datetime import datetime, timezone as dt_timezone
        from decimal import Decimal
        from django.core.cache import cache
        from .auth_utils import hash_password
        from .models import (
            AcademicSession,
            Branch,
            FeePlan,
            Installment,
            Student,
            StudentAdmission,
            SystemSetting,
            User,
        )

        cache.clear()
        self.branch = Branch.objects.create(name='Branch Four', code='BR4', is_active=True)
        self.session = AcademicSession.objects.create(
            name='2026-27',
            start_date=datetime(2026, 4, 1, tzinfo=dt_timezone.utc),
            end_date=datetime(2027, 3, 31, tzinfo=dt_timezone.utc),
            is_current=True,
            isActive=True,
        )
        self.old_session = AcademicSession.objects.create(
            name='2025-26',
            start_date=datetime(2025, 4, 1, tzinfo=dt_timezone.utc),
            end_date=datetime(2026, 3, 31, tzinfo=dt_timezone.utc),
            is_current=False,
            isActive=True,
        )
        pw_hash, salt = hash_password('Pass@1234')
        self.owner = User.objects.create(
            username='owner4',
            name='Owner Four',
            password=pw_hash,
            salt=salt,
            role='CLASS_OWNER',
            is_active=True,
        )
        self.student = Student.objects.create(
            student_code='ST-401',
            full_name='Student Four',
            parent_phone='9800000401',
        )
        self.adm = StudentAdmission.objects.create(
            student=self.student,
            branch=self.branch,
            session=self.session,
            roll_number='BR4-1',
            standard='11th Science',
            is_active=True,
        )
        self.fp = FeePlan.objects.create(
            admission=self.adm,
            session=self.session,
            total_fees=Decimal('10000.00'),
            total_discount=Decimal('0.00'),
            net_payable=Decimal('10000.00'),
        )
        self.inst = Installment.objects.create(
            fee_plan=self.fp,
            installment_no=1,
            label='Term 1',
            due_date=datetime(2026, 6, 1, tzinfo=dt_timezone.utc),
            amount_due=Decimal('10000.00'),
        )
        SystemSetting.objects.update_or_create(key='license_is_active', defaults={'value': 'true'})
        SystemSetting.objects.update_or_create(key='license_expiry_date', defaults={'value': '2030-01-01'})

    def tearDown(self):
        from django.core.cache import cache
        cache.clear()

    def _login_session(self, user):
        session = self.client.session
        session['user_id'] = str(user.id)
        session.save()

    def test_parse_non_negative_money_rejects_malformed_and_excessive(self):
        from decimal import Decimal
        from .views import parse_non_negative_money

        for bad_val in ('NaN', 'Infinity', '-1', '10000000000.00', 'abc'):
            with self.assertRaises(ValueError):
                parse_non_negative_money(bad_val, allow_blank=False)

        self.assertEqual(parse_non_negative_money('9999999999.99', allow_blank=False), Decimal('9999999999.99'))
        self.assertEqual(parse_non_negative_money('123.456', allow_blank=False), Decimal('123.46'))

    def test_collect_fee_overpayment_sequential_receipts_and_idempotent_reversal(self):
        from decimal import Decimal
        from .models import Payment, PreviousSessionDue
        from .views import generate_sequential_receipt_number

        r1 = generate_sequential_receipt_number(self.branch, self.session)
        r2 = generate_sequential_receipt_number(self.branch, self.session)
        self.assertNotEqual(r1, r2)
        self.assertTrue(r1.endswith('-BR4-REC1'))
        self.assertTrue(r2.endswith('-BR4-REC2'))

        self._login_session(self.owner)
        # Strict overpayment check: no 0.005 tolerance loophole via modal or collect view
        self.client.post(f'/fees/collect-modal/{self.student.id}/', {
            'admission_id': str(self.adm.id),
            'amount': '10000.005',
            'payment_mode': 'CASH',
        })
        self.client.post('/fees/collect/', {
            'action': 'collect_payment',
            'student_id': str(self.student.id),
            'target_type': 'ADMISSION',
            'admission_id': str(self.adm.id),
            'amount': '10000.01',
            'payment_mode': 'CASH',
        })
        self.assertEqual(Payment.objects.filter(student=self.student).count(), 0)

        # Previous session due collection + double reversal must not double-decrement collected_amount
        prev_due = PreviousSessionDue.objects.create(
            student=self.student,
            original_session=self.old_session,
            current_session=self.session,
            outstanding_amount=Decimal('3000.00'),
            collected_amount=Decimal('1000.00'),
        )
        self.client.post('/fees/collect/', {
            'action': 'collect_payment',
            'student_id': str(self.student.id),
            'target_type': 'PREVIOUS_DUE',
            'previous_due_id': str(prev_due.id),
            'amount': '500.00',
            'payment_mode': 'CASH',
        })
        pay = Payment.objects.get(student=self.student, previous_due=prev_due)
        prev_due.refresh_from_db()
        self.assertEqual(prev_due.collected_amount, Decimal('1500.00'))

        self.client.post('/fees/collect/', {
            'action': 'reverse_payment',
            'payment_id': str(pay.id),
            'refund_mode': 'CASH',
            'reversal_reason': 'First void',
        })
        self.client.post('/fees/collect/', {
            'action': 'reverse_payment',
            'payment_id': str(pay.id),
            'refund_mode': 'CASH',
            'reversal_reason': 'Duplicate void attempt',
        })
        pay.refresh_from_db()
        prev_due.refresh_from_db()
        self.assertTrue(pay.is_reversed)
        self.assertEqual(prev_due.collected_amount, Decimal('1000.00'))

    def test_delete_student_and_session_with_restrict_dependencies(self):
        from decimal import Decimal
        from .models import AcademicSession, Payment, PreviousSessionDue, Student

        prev_due = PreviousSessionDue.objects.create(
            student=self.student,
            original_session=self.old_session,
            current_session=self.session,
            outstanding_amount=Decimal('2000.00'),
            collected_amount=Decimal('500.00'),
        )
        pay = Payment.objects.create(
            student=self.student,
            branch=self.branch,
            session=self.session,
            previous_due=prev_due,
            receipt_number='REC-PREV-DEL-1',
            total_amount=Decimal('500.00'),
            payment_mode='CASH',
            is_reversed=False,
        )

        self._login_session(self.owner)
        # Session delete linked to PreviousSessionDue must fail gracefully instead of 500 RestrictedError
        sess_resp = self.client.post('/sessions/', {
            'action': 'delete',
            'session_id': str(self.old_session.id),
        })
        self.assertEqual(sess_resp.status_code, 302)
        self.assertTrue(AcademicSession.objects.filter(id=self.old_session.id).exists())

        # Active payment blocks permanent delete; once reversed, deleting student deletes payment before RESTRICT PreviousSessionDue
        self.client.post('/students/', {'action': 'delete', 'student_id': str(self.student.id)})
        self.assertTrue(Student.objects.filter(id=self.student.id).exists())
        pay.is_reversed = True
        pay.save(update_fields=['is_reversed'])

        stud_resp = self.client.post('/students/', {
            'action': 'delete',
            'student_id': str(self.student.id),
        })
        self.assertEqual(stud_resp.status_code, 302)
        self.assertFalse(Student.objects.filter(id=self.student.id).exists())
        self.assertFalse(PreviousSessionDue.objects.filter(id=prev_due.id).exists())

    def test_whatsapp_credit_atomic_decrement(self):
        from .models import SystemSetting
        from .whatsapp import deduct_whatsapp_credit

        SystemSetting.objects.update_or_create(key='whatsapp_credits_enforced', defaults={'value': 'true'})
        SystemSetting.objects.update_or_create(key='whatsapp_credits_balance', defaults={'value': '2'})
        SystemSetting.objects.update_or_create(key='whatsapp_messages_sent_count', defaults={'value': '0'})

        self.assertEqual(deduct_whatsapp_credit(), 1)
        self.assertEqual(deduct_whatsapp_credit(), 0)
        self.assertEqual(deduct_whatsapp_credit(), 0)

        self.assertEqual(SystemSetting.objects.get(key='whatsapp_credits_balance').value, '0')
        self.assertEqual(SystemSetting.objects.get(key='whatsapp_messages_sent_count').value, '3')

    def test_backup_security_validation_and_website_batch_flag(self):
        import os
        import tempfile
        import zipfile
        from .backup_service import (
            _extract_media_from_zip,
            _sanitize_summary_settings,
            _validate_sqlite_staging_file,
            execute_restore_from_file,
        )
        from .models import WebsiteBatchCard, WebsiteGalleryItem

        sanitized = _sanitize_summary_settings({
            'dev_otp_code': '999999',
            'whatsapp_meta_app_secret': 'top-secret',
            'institute_name': 'Sutawane Classes',
        })
        self.assertEqual(sanitized['dev_otp_code'], '***REDACTED***')
        self.assertEqual(sanitized['whatsapp_meta_app_secret'], '***REDACTED***')
        self.assertEqual(sanitized['institute_name'], 'Sutawane Classes')

        with tempfile.TemporaryDirectory() as tmp_dir:
            media_dir = os.path.join(tmp_dir, 'media')
            zip_path = os.path.join(tmp_dir, 'zipslip.zip')
            with zipfile.ZipFile(zip_path, 'w') as zf:
                zf.writestr('../../outside.txt', 'pwned')
                zf.writestr('media/photos/safe.jpg', b'JPEGDATA')

            with zipfile.ZipFile(zip_path, 'r') as zf:
                photos, _, _, total = _extract_media_from_zip(zf, media_dir)

            self.assertEqual(photos, 1)
            self.assertEqual(total, 1)
            self.assertFalse(os.path.exists(os.path.join(tmp_dir, 'outside.txt')))
            self.assertTrue(os.path.exists(os.path.join(media_dir, 'photos', 'safe.jpg')))

            bad_db = os.path.join(tmp_dir, 'bad.db')
            with open(bad_db, 'wb') as f:
                f.write(b'not-a-sqlite-header')
            with self.assertRaises(ValueError):
                _validate_sqlite_staging_file(bad_db)

            bad_zip = os.path.join(tmp_dir, 'corrupt.zip')
            with open(bad_zip, 'wb') as f:
                f.write(b'not-a-zip')
            with override_settings(BACKUPS_DIR=tmp_dir, MEDIA_ROOT=media_dir):
                with self.assertRaises(ValueError):
                    execute_restore_from_file(bad_zip, 'corrupt.zip')

        self._login_session(self.owner)
        self.client.post('/website-management/', {
            'action': 'add_batch',
            'title': 'Hidden Batch 2026',
            'category': 'science',
            'stream_tag': '12th',
            'sort_order': 'abc',
        })
        batch = WebsiteBatchCard.objects.get(title='Hidden Batch 2026')
        self.assertFalse(batch.is_active)

        self.client.post('/website-management/', {
            'action': 'add_gallery',
            'title': 'Safe Sort Video',
            'media_type': 'VIDEO',
            'video_url': 'https://youtu.be/dQw4w9WgXcQ',
            'sort_order': 'bad-int',
            'is_active': 'on',
        })
        gal = WebsiteGalleryItem.objects.get(title='Safe Sort Video')
        self.assertEqual(gal.sort_order, 0)


class Phase5ReportsExportsUITests(TestCase):
    def setUp(self):
        from datetime import datetime, timezone as dt_timezone
        from decimal import Decimal
        from zoneinfo import ZoneInfo
        from django.core.cache import cache
        from .auth_utils import hash_password
        from .models import (
            AcademicSession,
            Branch,
            ExpenseCategory,
            FeePlan,
            Student,
            StudentAdmission,
            SystemSetting,
            User,
        )

        cache.clear()
        self.ist = ZoneInfo('Asia/Kolkata')
        self.branch = Branch.objects.create(name='Main / Center: Alpha', code='BR5', is_active=True)
        self.old_session = AcademicSession.objects.create(
            name='2025-26',
            start_date=datetime(2025, 4, 1, 0, 0, tzinfo=self.ist),
            end_date=datetime(2026, 3, 31, 0, 0, tzinfo=self.ist),
            is_current=False,
            isActive=True,
        )
        self.session = AcademicSession.objects.create(
            name='2026-27',
            start_date=datetime(2026, 4, 1, 0, 0, tzinfo=self.ist),
            end_date=datetime(2027, 3, 31, 0, 0, tzinfo=self.ist),
            is_current=True,
            isActive=True,
        )
        pw_hash, salt = hash_password('Pass@1234')
        self.owner = User.objects.create(
            username='owner5',
            name='Owner & Audit <Admin>',
            password=pw_hash,
            salt=salt,
            role='CLASS_OWNER',
            is_active=True,
        )
        self.exp_cat = ExpenseCategory.objects.create(name='Utilities & Bills')
        self.student = Student.objects.create(
            student_code='ST-501',
            full_name='Aarav & Meera <Topper>',
            parent_phone='9800000501',
        )
        self.adm_old = StudentAdmission.objects.create(
            student=self.student,
            branch=self.branch,
            session=self.old_session,
            roll_number='BR5-OLD-1',
            standard='10th Board',
            is_active=True,
        )
        self.fp_old = FeePlan.objects.create(
            admission=self.adm_old,
            session=self.old_session,
            total_fees=Decimal('10000.00'),
            total_discount=Decimal('0.00'),
            net_payable=Decimal('10000.00'),
        )
        self.adm_cur = StudentAdmission.objects.create(
            student=self.student,
            branch=self.branch,
            session=self.session,
            roll_number='BR5-CUR-1',
            standard='11th Sci & Tech',
            is_active=True,
        )
        self.fp_cur = FeePlan.objects.create(
            admission=self.adm_cur,
            session=self.session,
            total_fees=Decimal('20000.00'),
            total_discount=Decimal('0.00'),
            net_payable=Decimal('20000.00'),
        )
        SystemSetting.objects.update_or_create(key='license_is_active', defaults={'value': 'true'})
        SystemSetting.objects.update_or_create(key='license_expiry_date', defaults={'value': '2030-01-01'})

    def tearDown(self):
        from django.core.cache import cache
        cache.clear()

    def _login_session(self, user):
        session = self.client.session
        session['user_id'] = str(user.id)
        session.save()

    def test_export_theme_escaping_and_sheet_title_sanitization(self):
        from .export_theme import safe_xml_text, sanitize_excel_sheet_title

        escaped = safe_xml_text('A & B <Class> "10"')
        self.assertIn('&amp;', escaped)
        self.assertIn('&lt;Class&gt;', escaped)
        self.assertNotIn('<Class>', escaped)

        used = set()
        t1 = sanitize_excel_sheet_title('11th/12th: Sci * [Batch]? Exceeding Thirty One Characters', existing=used)
        used.add(t1)
        t2 = sanitize_excel_sheet_title('11th/12th: Sci * [Batch]? Exceeding Thirty One Characters', existing=used)
        self.assertLessEqual(len(t1), 31)
        self.assertLessEqual(len(t2), 31)
        self.assertNotEqual(t1, t2)
        for bad_ch in ('\\', '/', '?', '*', ':', '[', ']'):
            self.assertNotIn(bad_ch, t1)

    def test_reports_export_standard_breakdown_large_pdf_modes_and_statement(self):
        import io
        from openpyxl import load_workbook
        from .reports_export import (
            export_payment_modes_excel,
            export_session_audit_excel,
            export_session_audit_pdf,
            export_statement_excel,
            export_statement_pdf,
        )

        std_rows = [
            {
                'standard': f'Batch {i} & Honors <Special>',
                'studentCount': i + 5,
                'totalFees': 50000.0,
                'collected': 30000.0,
                'pendingDues': 20000.0,
                'collectionRate': 60.0,
            }
            for i in range(1, 18)
        ]
        audit_payload = {
            'session': {'name': '2026-27 <Main & City>'},
            'summary': {
                'totalStudents': 100,
                'totalFeesAgreed': 850000.0,
                'totalCollections': 510000.0,
                'totalPendingDues': 340000.0,
                'totalExpenses': 40000.0,
                'netSurplus': 470000.0,
                'isSurplus': True,
                'collectionEfficiency': 60.0,
            },
            'branchBreakdown': [{
                'branchName': 'Main / Campus',
                'branchCode': 'BR5',
                'studentsCount': 100,
                'totalFees': 850000.0,
                'collections': 510000.0,
                'pendingDues': 340000.0,
                'expenses': 40000.0,
                'netSurplus': 470000.0,
                'collectionRate': 60.0,
            }],
            'standardBreakdown': std_rows,
            'monthlyTrend': [{'monthLabel': f'Month {i}', 'collections': 10000.0, 'expenses': 2000.0} for i in range(1, 16)],
        }
        wb = load_workbook(io.BytesIO(export_session_audit_excel(audit_payload, {'branch_name': 'All & Main'})))
        ws2_vals = [cell for row in wb.worksheets[1].iter_rows(values_only=True) for cell in row if cell is not None]
        self.assertIn('Batch 1 & Honors <Special>', ws2_vals)

        pdf_audit = export_session_audit_pdf(audit_payload, {'branch_name': 'All & Main'})
        self.assertTrue(pdf_audit.startswith(b'%PDF-'))

        # Payment modes: zero collections safety + Cheque prevents inflated Cash Share
        zero_wb = load_workbook(io.BytesIO(export_payment_modes_excel({'modes': []})))
        self.assertIn('0.0%', str(zero_wb.worksheets[1]['B7'].value))

        modes_wb = load_workbook(io.BytesIO(export_payment_modes_excel({
            'modes': [
                {'mode': 'CASH', 'label': 'Cash Counter', 'amount': 2000.0, 'count': 2, 'percentage': 20.0},
                {'mode': 'BANK_TRANSFER', 'label': 'NEFT & Bank Transfer', 'amount': 5000.0, 'count': 1, 'percentage': 50.0},
                {'mode': 'CHEQUE', 'label': 'Cheque', 'amount': 3000.0, 'count': 1, 'percentage': 30.0},
            ]
        })))
        ins_sheet = modes_wb.worksheets[1]
        self.assertEqual(ins_sheet['B7'].value, '50.0%')
        self.assertEqual(ins_sheet['B8'].value, '20.0%')

        stmt_payload = {
            'summary': {
                'totalCollections': 10000.0,
                'collectionsCount': 2,
                'totalRefunds': 1500.0,
                'refundsCount': 1,
                'totalExpenses': 2500.0,
                'expensesCount': 1,
                'netMovement': 6000.0,
                'isProfit': True,
                'collectionsByMode': {'CASH': {'amount': 10000.0, 'count': 2}},
                'expensesByMode': {'CASH': {'amount': 2500.0, 'count': 1}},
                'expensesByCategory': {'Utilities & Bills': {'amount': 2500.0, 'count': 1}},
            },
            'collections': [],
            'expenses': [],
            'refunds': [],
        }
        stmt_wb = load_workbook(io.BytesIO(export_statement_excel(stmt_payload, {'period_label': 'Today'})))
        ws_summary = stmt_wb.worksheets[0]
        exp_rows = [r for r in range(5, 10) if ws_summary.cell(row=r, column=1).value == 'Total Center Expenditures']
        self.assertEqual(len(exp_rows), 1)
        self.assertTrue(str(ws_summary.cell(row=exp_rows[0], column=2).font.color.rgb).endswith('DC2626'))

        stmt_pdf = export_statement_pdf(stmt_payload, {'period_label': 'Today'})
        self.assertTrue(stmt_pdf.startswith(b'%PDF-'))

    def test_voided_receipts_excluded_from_ledger_and_user_report_exports(self):
        import io
        from datetime import datetime
        from decimal import Decimal
        from openpyxl import load_workbook
        from .models import Payment
        from .student_ledger_export import export_student_ledger_excel, export_student_ledger_pdf
        from .student_ledger_service import build_student_ledger_payload

        p_ok = Payment.objects.create(
            student=self.student,
            branch=self.branch,
            admission=self.adm_cur,
            session=self.session,
            receipt_number='BR5-OK-1',
            total_amount=Decimal('5000.00'),
            payment_mode='CASH',
            received_by=self.owner,
            created_by=self.owner,
            is_reversed=False,
        )
        Payment.objects.create(
            student=self.student,
            branch=self.branch,
            admission=self.adm_cur,
            session=self.session,
            receipt_number='BR5-VOID-1',
            total_amount=Decimal('4000.00'),
            payment_mode='UPI',
            received_by=self.owner,
            created_by=self.owner,
            is_reversed=True,
            reversal_reason='Wrong & entry <test>',
        )

        ledger = build_student_ledger_payload(str(self.student.id))
        wb_ledger = load_workbook(io.BytesIO(export_student_ledger_excel(ledger)))
        ws3 = wb_ledger.worksheets[2]
        voided_cells = [str(ws3.cell(row=r, column=2).value) for r in range(5, ws3.max_row + 1)]
        self.assertIn('BR5-VOID-1 (VOIDED)', voided_cells)
        total_row = ws3.max_row
        self.assertAlmostEqual(float(ws3.cell(row=total_row, column=10).value), 5000.0)
        self.assertAlmostEqual(float(ws3.cell(row=total_row, column=11).value), 5000.0)
        self.assertTrue(export_student_ledger_pdf(ledger).startswith(b'%PDF-'))

        self._login_session(self.owner)
        today_local = datetime.now(self.ist).date().strftime('%Y-%m-%d')
        resp_xl = self.client.get(
            f'/reports/user/?preset=custom&start_date={today_local}&end_date={today_local}&export=excel'
        )
        self.assertEqual(resp_xl.status_code, 200)
        wb_user = load_workbook(io.BytesIO(resp_xl.content))
        ws_col = wb_user.worksheets[1]
        self.assertAlmostEqual(float(ws_col.cell(row=ws_col.max_row, column=11).value), 5000.0)
        self.assertIn('Voided', str(ws_col.cell(row=ws_col.max_row, column=1).value))

        resp_pdf = self.client.get(
            f'/reports/user/?preset=custom&start_date={today_local}&end_date={today_local}&export=pdf'
        )
        self.assertEqual(resp_pdf.status_code, 200)
        self.assertTrue(resp_pdf.content.startswith(b'%PDF-'))

        p_ok.delete()

    def test_all_sessions_audit_end_of_day_expenses_daily_bounds_and_full_student_export(self):
        import io
        from datetime import datetime
        from decimal import Decimal
        from openpyxl import load_workbook
        from .models import Expense, PreviousSessionDue, Student, StudentAdmission, FeePlan

        PreviousSessionDue.objects.create(
            student=self.student,
            original_session=self.old_session,
            current_session=self.session,
            outstanding_amount=Decimal('10000.00'),
            collected_amount=Decimal('0.00'),
        )
        # Expense recorded at 15:30 IST on the session end_date (when end_date is stored at midnight)
        Expense.objects.create(
            branch=self.branch,
            category=self.exp_cat,
            amount=Decimal('1250.00'),
            expense_date=datetime(2027, 3, 31, 15, 30, tzinfo=self.ist),
            description='Closing day stationery',
            payment_mode='CASH',
            created_by=self.owner,
        )

        self._login_session(self.owner)

        # 1. ALL sessions must NOT double-count PreviousSessionDue on top of FeePlans (10k + 20k = 30k, not 40k)
        res_all = self.client.get('/api/reports/session-audit/?session_id=ALL')
        self.assertEqual(res_all.status_code, 200)
        audit_all = res_all.json()
        self.assertAlmostEqual(float(audit_all['summary']['totalFeesAgreed']), 30000.0)
        self.assertAlmostEqual(float(audit_all['summary']['totalPendingDues']), 30000.0)

        # 2. Specific session includes afternoon expense on session.end_date
        res_cur = self.client.get(f'/api/reports/session-audit/?session_id={self.session.id}')
        self.assertEqual(res_cur.status_code, 200)
        audit_cur = res_cur.json()
        self.assertAlmostEqual(float(audit_cur['summary']['totalExpenses']), 1250.0)

        # 3. Dashboard ALL sessions branch_comparison matches non-double-counted dues
        dash_res = self.client.get('/app/?session_id=ALL')
        self.assertEqual(dash_res.status_code, 200)

        # 4. Daily reports invalid out-of-range year/month does not raise 500
        bad_daily = self.client.get('/reports/daily/?mode=MONTHLY&month=999&year=99999')
        self.assertEqual(bad_daily.status_code, 200)

        # 5. User report scoped to old_session excludes 2027 expense
        usr_res = self.client.get(
            f'/reports/user/?preset=custom&start_date=2025-04-01&end_date=2027-04-05&session_id={self.old_session.id}'
        )
        self.assertEqual(usr_res.status_code, 200)
        self.assertNotContains(usr_res, 'Closing day stationery')

        # 6. Students directory export returns ALL filtered rows beyond page_size=25
        for idx in range(2, 29):
            st = Student.objects.create(
                student_code=f'ST-5{idx:02d}',
                full_name=f'Export Student {idx:02d}',
                parent_phone=f'9800001{idx:03d}',
            )
            adm = StudentAdmission.objects.create(
                student=st,
                branch=self.branch,
                session=self.session,
                roll_number=f'BR5-{idx}',
                standard='11th Sci & Tech',
                is_active=True,
            )
            FeePlan.objects.create(
                admission=adm,
                session=self.session,
                total_fees=Decimal('5000.00'),
                total_discount=Decimal('0.00'),
                net_payable=Decimal('5000.00'),
            )

        exp_students = self.client.get(f'/students/?session_id={self.session.id}&page_size=25&export=excel')
        self.assertEqual(exp_students.status_code, 200)
        wb_st = load_workbook(io.BytesIO(exp_students.content))
        ws_st = wb_st.worksheets[0]
        # Rows 5..(5 + 28 - 1) = 28 students (row 4 is header, final row is Grand Total)
        exported_codes = {
            ws_st.cell(row=r, column=2).value
            for r in range(5, ws_st.max_row)
            if ws_st.cell(row=r, column=2).value
        }
        self.assertGreaterEqual(len(exported_codes), 28)


class LogoBrandingAssetsTests(TestCase):
    def setUp(self):
        from datetime import datetime, timezone as dt_timezone
        from django.core.cache import cache
        from .auth_utils import hash_password
        from .models import AcademicSession, Branch, Student, StudentAdmission, SystemSetting, User

        cache.clear()
        self.branch = Branch.objects.create(
            name='Branch Branding',
            class_name='Sutawane Branch Center',
            code='BRB',
            address='Branch Street 12',
            phone='9111111111',
            is_active=True,
        )
        self.branch_no_logo = Branch.objects.create(name='Plain Branch', code='BRP', is_active=True)
        self.session = AcademicSession.objects.create(
            name='2026-27',
            start_date=datetime(2026, 4, 1, tzinfo=dt_timezone.utc),
            end_date=datetime(2027, 3, 31, tzinfo=dt_timezone.utc),
            is_current=True,
            isActive=True,
        )
        pw_hash, salt = hash_password('Pass@1234')
        self.owner = User.objects.create(
            username='brandowner',
            name='Brand Owner',
            password=pw_hash,
            salt=salt,
            role='CLASS_OWNER',
            is_active=True,
        )
        self.student = Student.objects.create(
            student_code='ST-LOG-1',
            full_name='Logo Student',
            parent_phone='9800000999',
        )
        self.adm = StudentAdmission.objects.create(
            student=self.student,
            branch=self.branch,
            session=self.session,
            roll_number='BRB-1',
            standard='12th Science',
            is_active=True,
        )
        SystemSetting.objects.update_or_create(key='license_is_active', defaults={'value': 'true'})
        SystemSetting.objects.update_or_create(key='license_expiry_date', defaults={'value': '2030-01-01'})

    def tearDown(self):
        from django.core.cache import cache
        cache.clear()

    @staticmethod
    def _make_png_bytes(color):
        import io
        from PIL import Image
        buf = io.BytesIO()
        img = Image.new('RGB', (32, 32), color=color)
        img.save(buf, format='PNG')
        return buf.getvalue()

    def _login_session(self, user, branch_id='ALL'):
        session = self.client.session
        session['user_id'] = str(user.id)
        session['selected_branch_id'] = branch_id
        session.save()

    def test_settings_logo_drives_software_icons_while_branch_logo_stays_on_billing(self):
        import tempfile
        from decimal import Decimal
        from django.core.files.uploadedfile import SimpleUploadedFile
        from django.test import override_settings
        from .models import Payment, SystemSetting

        master_png = self._make_png_bytes((220, 38, 38))
        branch_png = self._make_png_bytes((37, 99, 235))

        with tempfile.TemporaryDirectory() as tmp_media:
            with override_settings(MEDIA_ROOT=tmp_media):
                self._login_session(self.owner, branch_id=str(self.branch.id))

                # 1. Upload Settings Official Logo
                upload = SimpleUploadedFile('master.png', master_png, content_type='image/png')
                res_up = self.client.post('/settings/', {
                    'action': 'upload_logo',
                    'active_tab': 'profile',
                    'logo': upload,
                })
                self.assertEqual(res_up.status_code, 302)

                # 2. Upload separate dedicated Branch Logo on Branch page
                b_upload = SimpleUploadedFile('branch.png', branch_png, content_type='image/png')
                res_br = self.client.post('/branches/', {
                    'action': 'update',
                    'branch_id': str(self.branch.id),
                    'name': self.branch.name,
                    'class_name': self.branch.class_name,
                    'code': self.branch.code,
                    'address': self.branch.address,
                    'phone': self.branch.phone,
                    'logo': b_upload,
                })
                self.assertEqual(res_br.status_code, 302)
                self.branch.refresh_from_db()
                self.assertTrue(self.branch.logo_url.startswith('/media/photos/'))

                # 3. Settings preview uses /institute-logo/?v=... (never raw broken /media/)
                settings_page = self.client.get('/settings/')
                self.assertEqual(settings_page.status_code, 200)
                self.assertTrue(settings_page.context['settings_logo_exists'])
                preview_url = settings_page.context['settings_logo_preview_url']
                self.assertTrue(preview_url.startswith('/institute-logo/?v='))
                self.assertContains(settings_page, preview_url)

                # 4. Selected branch with its own logo does NOT override sidebar/software logo or favicon
                dash = self.client.get('/app/')
                self.assertEqual(dash.status_code, 200)
                self.assertEqual(dash.context['active_logo_url'], preview_url)
                self.assertEqual(dash.context['software_logo_url'], preview_url)
                self.assertIn('/institute-logo/?kind=favicon&amp;v=', dash.content.decode('utf-8'))

                # 5. Public pages & login page also use Settings logo & favicon (including footer/drawer)
                pub = self.client.get('/')
                self.assertEqual(pub.status_code, 200)
                self.assertIn(preview_url, pub.content.decode('utf-8'))
                from django.test import Client
                anon_client = Client()
                login_pg = anon_client.get('/login/')
                self.assertEqual(login_pg.status_code, 200)
                self.assertEqual(login_pg.context['active_logo_url'], preview_url)
                self.assertIn('/institute-logo/?kind=favicon&amp;v=', login_pg.content.decode('utf-8'))

                # 6. /institute-logo/ returns HTTP 200 with uploaded PNG even when license is locked
                SystemSetting.objects.update_or_create(key='license_is_active', defaults={'value': 'false'})
                asset_resp = self.client.get(preview_url)
                self.assertEqual(asset_resp.status_code, 200)
                self.assertEqual(asset_resp['Content-Type'], 'image/png')
                self.assertTrue(asset_resp.content.startswith(b'\x89PNG'))
                SystemSetting.objects.update_or_create(key='license_is_active', defaults={'value': 'true'})

                # 7. Receipt billing keeps Branch logo & branch details on fee receipts
                pay = Payment.objects.create(
                    student=self.student,
                    branch=self.branch,
                    admission=self.adm,
                    session=self.session,
                    receipt_number='BRB-REC-1',
                    total_amount=Decimal('2500.00'),
                    payment_mode='CASH',
                    received_by=self.owner,
                    created_by=self.owner,
                )
                rec_print = self.client.get(f'/fees/receipts/{pay.id}/print/')
                self.assertEqual(rec_print.status_code, 200)
                rec_html = rec_print.content.decode('utf-8')
                self.assertIn(f'/branch-logo/{self.branch.id}/', rec_html)
                self.assertIn('SUTAWANE BRANCH CENTER', rec_html)

                b_asset = self.client.get(f'/branch-logo/{self.branch.id}/')
                self.assertEqual(b_asset.status_code, 200)
                self.assertTrue(b_asset.content.startswith(b'\x89PNG'))

                # Plain branch without custom logo falls back cleanly
                plain_asset = self.client.get(f'/branch-logo/{self.branch_no_logo.id}/')
                self.assertEqual(plain_asset.status_code, 200)

                # 8. Missing file on disk surfaces clean missing state in Settings instead of broken img
                SystemSetting.objects.update_or_create(
                    key='logo_url',
                    defaults={'value': '/media/photos/deleted-missing.png'},
                )
                missing_pg = self.client.get('/settings/')
                self.assertEqual(missing_pg.status_code, 200)
                self.assertTrue(missing_pg.context['settings_logo_missing'])
                self.assertContains(missing_pg, 'File Missing')
                self.assertEqual(missing_pg.context['active_logo_url'], '/static/images/logo-master.png')

                # 9. Remove logo reverts cleanly to static fallbacks and still returns 200 on /institute-logo/
                self.client.post('/settings/', {'action': 'remove_logo', 'active_tab': 'profile'})
                after_rm = self.client.get('/settings/')
                self.assertFalse(after_rm.context['settings_logo_exists'])
                self.assertEqual(after_rm.context['software_favicon_url'], '/static/images/favicon.png')
                self.assertEqual(self.client.get('/institute-logo/').status_code, 200)


def _solve_captcha_for_test(token: str) -> str:
    """
    Test-only helper that recovers the arithmetic solution from a valid
    TimestampSigner token using the project SECRET_KEY without exposing
    any bypass in application views.
    """
    import hmac
    from django.conf import settings
    from django.core.signing import TimestampSigner
    from .captcha_utils import CAPTCHA_SIGNER_SALT, _compute_answer_hash

    payload = TimestampSigner(salt=CAPTCHA_SIGNER_SALT).unsign_object(token)
    scope = payload['s']
    nonce = payload['n']
    expected_hash = payload['h']
    for candidate in range(0, 100):
        if hmac.compare_digest(expected_hash, _compute_answer_hash(scope, nonce, str(candidate))):
            return str(candidate)
    raise AssertionError('Could not solve test CAPTCHA token in expected integer range')


class AntiBotCaptchaSecurityTests(TestCase):
    def setUp(self):
        from django.core.cache import cache
        from .auth_utils import hash_password
        from .models import User, SystemSetting

        cache.clear()
        SystemSetting.objects.update_or_create(key='license_is_active', defaults={'value': 'true'})
        pw_hash, pw_salt = hash_password('sutawane@123')
        self.owner = User.objects.create(
            username='sutawane',
            name='Class Owner',
            password=pw_hash,
            salt=pw_salt,
            role='CLASS_OWNER',
            is_active=True,
        )

    def _fetch_challenge(self, scope='public_inquiry'):
        resp = self.client.get(reverse('api_captcha_challenge') + f'?scope={scope}')
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data['success'])
        return data['captcha']

    def test_captcha_challenge_endpoint_and_zero_anonymous_sessions(self):
        import base64
        from django.contrib.sessions.models import Session
        from .models import SystemSetting

        before_sessions = Session.objects.count()
        for path in ('/', '/contact/', '/login/'):
            resp = self.client.get(path)
            self.assertEqual(resp.status_code, 200, path)

        ch = self._fetch_challenge('public_inquiry')
        self.assertTrue(ch['image_data_url'].startswith('data:image/png;base64,'))
        raw_png = base64.b64decode(ch['image_data_url'].split(',', 1)[1])
        self.assertTrue(raw_png.startswith(b'\x89PNG'))
        self.assertEqual(Session.objects.count(), before_sessions)

        # Invalid scope rejected cleanly
        bad_scope = self.client.get(reverse('api_captcha_challenge') + '?scope=admin_bypass')
        self.assertEqual(bad_scope.status_code, 400)

        # Still works when license is locked so /login/ remains accessible
        SystemSetting.objects.update_or_create(key='license_is_active', defaults={'value': 'false'})
        locked_resp = self.client.get(reverse('api_captcha_challenge') + '?scope=dev_otp')
        self.assertEqual(locked_resp.status_code, 200)

    def test_public_inquiry_blocks_bots_replays_and_honeypots_but_allows_verified_humans(self):
        from .models import WebsiteInquiry

        # 1. Missing CAPTCHA blocked before DB insert
        resp_missing = self.client.post(
            reverse('api_public_inquiry'),
            data={'student_name': 'Bot User', 'phone': '9876543210'},
            content_type='application/json',
        )
        self.assertEqual(resp_missing.status_code, 400)
        self.assertTrue(resp_missing.json().get('captcha_error'))
        self.assertIn('captcha', resp_missing.json())
        self.assertEqual(WebsiteInquiry.objects.count(), 0)

        # 2. Wrong CAPTCHA blocked AND burns single-use nonce so token cannot be brute-forced
        ch1 = self._fetch_challenge('public_inquiry')
        correct_ans1 = _solve_captcha_for_test(ch1['token'])
        wrong_ans1 = '999' if correct_ans1 != '999' else '998'
        resp_wrong = self.client.post(
            reverse('api_public_inquiry'),
            data={
                'student_name': 'Bot Bruteforce',
                'phone': '9876543210',
                'captcha_token': ch1['token'],
                'captcha_answer': wrong_ans1,
            },
            content_type='application/json',
        )
        self.assertEqual(resp_wrong.status_code, 400)
        self.assertEqual(WebsiteInquiry.objects.count(), 0)

        resp_burned = self.client.post(
            reverse('api_public_inquiry'),
            data={
                'student_name': 'Bot Bruteforce Retry',
                'phone': '9876543210',
                'captcha_token': ch1['token'],
                'captcha_answer': correct_ans1,
            },
            content_type='application/json',
        )
        self.assertEqual(resp_burned.status_code, 400)
        self.assertEqual(WebsiteInquiry.objects.count(), 0)

        # 3. Cross-scope token (login_owner) rejected on public_inquiry endpoint
        login_ch = self._fetch_challenge('login_owner')
        login_ans = _solve_captcha_for_test(login_ch['token'])
        resp_cross = self.client.post(
            reverse('api_public_inquiry'),
            data={
                'student_name': 'Cross Scope Bot',
                'phone': '9876543210',
                'captcha_token': login_ch['token'],
                'captcha_answer': login_ans,
            },
            content_type='application/json',
        )
        self.assertEqual(resp_cross.status_code, 400)
        self.assertEqual(WebsiteInquiry.objects.count(), 0)

        # 4. Populated honeypot field rejected even with valid CAPTCHA
        hp_ch = self._fetch_challenge('public_inquiry')
        hp_ans = _solve_captcha_for_test(hp_ch['token'])
        resp_hp = self.client.post(
            reverse('api_public_inquiry'),
            data={
                'student_name': 'Honeypot Bot',
                'phone': '9876543210',
                'captcha_token': hp_ch['token'],
                'captcha_answer': hp_ans,
                'website_hp': 'https://spam-seo-links.invalid',
            },
            content_type='application/json',
        )
        self.assertEqual(resp_hp.status_code, 400)
        self.assertEqual(WebsiteInquiry.objects.count(), 0)

        # 5. Valid solved CAPTCHA creates WebsiteInquiry and burns token against replay
        ok_ch = self._fetch_challenge('public_inquiry')
        ok_ans = _solve_captcha_for_test(ok_ch['token'])
        resp_ok = self.client.post(
            reverse('api_public_inquiry'),
            data={
                'student_name': 'Aarav Kulkarni',
                'phone': '9823012345',
                'standard_course': '11th Science (PCB/PCM)',
                'preferred_branch': 'Vaijapur (Main Campus)',
                'message': 'Need morning batch schedule',
                'captcha_token': ok_ch['token'],
                'captcha_answer': ok_ans,
                'website_hp': '',
            },
            content_type='application/json',
        )
        self.assertEqual(resp_ok.status_code, 200)
        payload = resp_ok.json()
        self.assertTrue(payload['success'], payload)
        self.assertIn('captcha', payload)
        self.assertEqual(WebsiteInquiry.objects.count(), 1)

        # Replay of same valid token rejected
        resp_replay = self.client.post(
            reverse('api_public_inquiry'),
            data={
                'student_name': 'Replay Attempt',
                'phone': '9823012345',
                'captcha_token': ok_ch['token'],
                'captcha_answer': ok_ans,
            },
            content_type='application/json',
        )
        self.assertEqual(resp_replay.status_code, 400)
        self.assertEqual(WebsiteInquiry.objects.count(), 1)

    def test_owner_login_requires_valid_single_use_captcha_and_blocks_bots(self):
        # Missing CAPTCHA on valid credentials must fail
        resp_no_cap = self.client.post(reverse('login'), {
            'login_type': 'owner',
            'username': 'sutawane',
            'password': 'sutawane@123',
        })
        self.assertEqual(resp_no_cap.status_code, 200)
        self.assertIsNone(self.client.session.get('user_id'))

        # Wrong CAPTCHA answer must fail and burn token
        ch = self._fetch_challenge('login_owner')
        ans = _solve_captcha_for_test(ch['token'])
        wrong_ans = '999' if ans != '999' else '998'
        resp_wrong = self.client.post(reverse('login'), {
            'login_type': 'owner',
            'username': 'sutawane',
            'password': 'sutawane@123',
            'captcha_token': ch['token'],
            'captcha_answer': wrong_ans,
        })
        self.assertEqual(resp_wrong.status_code, 200)
        self.assertIsNone(self.client.session.get('user_id'))

        # Reusing burned token with right answer must still fail
        resp_reuse = self.client.post(reverse('login'), {
            'login_type': 'owner',
            'username': 'sutawane',
            'password': 'sutawane@123',
            'captcha_token': ch['token'],
            'captcha_answer': ans,
        })
        self.assertEqual(resp_reuse.status_code, 200)
        self.assertIsNone(self.client.session.get('user_id'))

        # Fresh solved login_owner CAPTCHA succeeds
        ch_ok = self._fetch_challenge('login_owner')
        ans_ok = _solve_captcha_for_test(ch_ok['token'])
        resp_ok = self.client.post(reverse('login'), {
            'login_type': 'owner',
            'username': 'sutawane',
            'password': 'sutawane@123',
            'captcha_token': ch_ok['token'],
            'captcha_answer': ans_ok,
        })
        self.assertEqual(resp_ok.status_code, 302)
        self.assertEqual(self.client.session.get('user_id'), str(self.owner.id))

    @override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
    def test_developer_send_otp_blocks_unverified_bots_without_sending_email(self):
        # Missing CAPTCHA -> blocked, 0 emails sent
        r1 = self.client.post(
            reverse('api_developer_send_otp'),
            data={'email': AUTHORIZED_DEVELOPER_EMAIL},
            content_type='application/json',
        )
        self.assertEqual(r1.status_code, 400)
        self.assertEqual(len(mail.outbox), 0)

        # Populated honeypot -> blocked, 0 emails sent
        ch = self._fetch_challenge('dev_otp')
        ans = _solve_captcha_for_test(ch['token'])
        r2 = self.client.post(
            reverse('api_developer_send_otp'),
            data={
                'email': AUTHORIZED_DEVELOPER_EMAIL,
                'captcha_token': ch['token'],
                'captcha_answer': ans,
                'website_hp': 'bot',
            },
            content_type='application/json',
        )
        self.assertEqual(r2.status_code, 400)
        self.assertEqual(len(mail.outbox), 0)

    def test_all_open_public_pages_render_captcha_widgets_cleanly(self):
        for path in ('/', '/batches/', '/gallery/photos/', '/gallery/videos/', '/about/', '/contact/', '/login/'):
            resp = self.client.get(path)
            self.assertEqual(resp.status_code, 200, path)
            body = resp.content.decode('utf-8')
            self.assertIn('data-captcha-widget="true"', body, path)
            self.assertIn('name="website_hp"', body, path)
            self.assertIn('captcha.js', body, path)

        self.assertIn('id="landingInquiryCaptcha"', self.client.get('/').content.decode('utf-8'))
        self.assertIn('id="contactInquiryCaptcha"', self.client.get('/contact/').content.decode('utf-8'))
        login_html = self.client.get('/login/').content.decode('utf-8')
        self.assertIn('id="ownerLoginCaptcha"', login_html)
        self.assertIn('id="devOtpCaptcha"', login_html)

    def test_public_inquiry_enforces_csrf_token_after_challenge_fetch(self):
        from django.test import Client
        from .models import WebsiteInquiry

        csrf_client = Client(enforce_csrf_checks=True)
        ch_resp = csrf_client.get(reverse('api_captcha_challenge') + '?scope=public_inquiry')
        self.assertEqual(ch_resp.status_code, 200)
        self.assertIn('csrftoken', csrf_client.cookies)
        token = ch_resp.json()['captcha']['token']
        ans = _solve_captcha_for_test(token)
        csrf_val = csrf_client.cookies['csrftoken'].value

        # Without X-CSRFToken, CSRF middleware blocks request cleanly (403) without burning DB rows
        no_csrf = csrf_client.post(
            reverse('api_public_inquiry'),
            data={
                'student_name': 'Missing CSRF',
                'phone': '9823012345',
                'captcha_token': token,
                'captcha_answer': ans,
            },
            content_type='application/json',
        )
        self.assertEqual(no_csrf.status_code, 403)
        self.assertEqual(WebsiteInquiry.objects.count(), 0)

        # With X-CSRFToken + solved CAPTCHA, submission succeeds
        ok_csrf = csrf_client.post(
            reverse('api_public_inquiry'),
            data={
                'student_name': 'Browser Visitor',
                'phone': '9823012345',
                'captcha_token': token,
                'captcha_answer': ans,
            },
            content_type='application/json',
            HTTP_X_CSRFTOKEN=csrf_val,
        )
        self.assertEqual(ok_csrf.status_code, 200)
        self.assertTrue(ok_csrf.json()['success'])
        self.assertEqual(WebsiteInquiry.objects.count(), 1)


class WhatsAppBridgeProxyTests(TestCase):
    def setUp(self):
        from .auth_utils import hash_password
        from .models import User, SystemSetting

        SystemSetting.objects.update_or_create(key='license_is_active', defaults={'value': 'true'})
        SystemSetting.objects.update_or_create(key='whatsapp_endpoint', defaults={'value': 'http://localhost:3000/send'})
        pw_hash, pw_salt = hash_password('ownerpass123')
        self.owner = User.objects.create(
            username='owner_wa',
            name='Owner User',
            password=pw_hash,
            salt=pw_salt,
            role='CLASS_OWNER',
            is_active=True,
        )
        sess = self.client.session
        sess['user_id'] = str(self.owner.id)
        sess.save()

    def test_bridge_connection_prefers_ipv4_loopback_for_localhost(self):
        from .views import _get_whatsapp_bridge_connection

        bases, headers = _get_whatsapp_bridge_connection({
            'whatsapp_endpoint': 'http://localhost:3000/send',
            'whatsapp_bridge_token': 'secret-bridge-tok',
        })
        self.assertGreaterEqual(len(bases), 2)
        self.assertEqual(bases[0], 'http://127.0.0.1:3000')
        self.assertIn('http://localhost:3000', bases)
        self.assertEqual(headers.get('X-Bridge-Token'), 'secret-bridge-tok')

    def test_whatsapp_status_and_qr_proxy_handle_qr_ready_and_initializing(self):
        import base64
        import json
        from unittest.mock import patch

        sample_png = b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR'
        sample_data_url = 'data:image/png;base64,' + base64.b64encode(sample_png).decode('ascii')

        class _FakeResp:
            def __init__(self, payload, status=200):
                self._raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode('utf-8')
                self.status = status

            def read(self):
                return self._raw

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

        def fake_urlopen(req, timeout=2.0):
            url = req.full_url
            if url.endswith('/health'):
                return _FakeResp({'success': True, 'status': 'QR_READY', 'isReady': False, 'qrDataUrl': None})
            if url.endswith('/qr?json=true'):
                return _FakeResp({'success': True, 'status': 'QR_READY', 'qrDataUrl': sample_data_url})
            return _FakeResp({'success': True})

        with patch('urllib.request.urlopen', side_effect=fake_urlopen):
            status_resp = self.client.get(reverse('api_whatsapp_status'))
            self.assertEqual(status_resp.status_code, 200)
            st_data = status_resp.json()
            self.assertEqual(st_data['status'], 'QR_READY')
            self.assertEqual(st_data['qrDataUrl'], sample_data_url)

            qr_img_resp = self.client.get(reverse('api_whatsapp_qr') + '?format=img')
            self.assertEqual(qr_img_resp.status_code, 200)
            self.assertEqual(qr_img_resp['Content-Type'], 'image/png')
            self.assertEqual(qr_img_resp.content, sample_png)

    def test_whatsapp_action_routes_reset_to_logout_and_restart_cleanly(self):
        import json
        from unittest.mock import patch

        called_urls = []

        class _FakeActionResp:
            def __init__(self, body):
                self._body = json.dumps(body).encode('utf-8')
                self.status = 200

            def read(self):
                return self._body

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

        def fake_urlopen(req, timeout=5.0):
            called_urls.append((req.full_url, req.get_method()))
            return _FakeActionResp({'success': True, 'status': 'INITIALIZING'})

        with patch('urllib.request.urlopen', side_effect=fake_urlopen):
            r1 = self.client.post(reverse('api_whatsapp_action'), {'action': 'reset'})
            self.assertEqual(r1.status_code, 200)
            r2 = self.client.post(
                reverse('api_whatsapp_action'),
                data={'action': 'restart'},
                content_type='application/json',
            )
            self.assertEqual(r2.status_code, 200)

        self.assertTrue(called_urls[0][0].endswith('/logout'))
        self.assertTrue(called_urls[1][0].endswith('/restart'))

    def test_settings_page_includes_qr_reset_controls_and_no_eager_broken_img(self):
        resp = self.client.get(reverse('settings_manage') + '?tab=whatsapp')
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode('utf-8')
        self.assertIn('id="resetQrSessionBtn"', html)
        self.assertIn('id="bridgeQrDiagBox"', html)
        self.assertIn('window.resetBridgeSessionForQr', html)
        self.assertIn('id="bridgeQrImg" src=""', html)


class BatchPromotionWorkflowTests(TestCase):
    def setUp(self):
        from datetime import datetime
        from decimal import Decimal
        from django.utils import timezone
        from .auth_utils import hash_password
        from .models import AcademicSession, Branch, Course, FeePlan, Student, StudentAdmission, SystemSetting, User

        SystemSetting.objects.update_or_create(key='license_is_active', defaults={'value': 'true'})
        pw_hash, pw_salt = hash_password('pass1234')
        self.owner = User.objects.create(
            username='batch_owner',
            name='Batch Owner',
            password=pw_hash,
            salt=pw_salt,
            role='CLASS_OWNER',
            is_active=True,
        )
        session = self.client.session
        session['user_id'] = str(self.owner.id)
        session['user_role'] = 'CLASS_OWNER'
        session.save()

        self.branch = Branch.objects.create(name='Kopargaon', code='KPG', is_active=True)
        self.course = Course.objects.create(name='11th - CET', code='11-CET', default_fee=Decimal('22000.00'), is_active=True)
        self.session_curr = AcademicSession.objects.create(
            name='2027-28',
            display_name='2027-28',
            start_date=timezone.make_aware(datetime(2027, 4, 1)),
            end_date=timezone.make_aware(datetime(2028, 3, 31)),
            is_current=True,
            isActive=True,
        )
        self.session_next = AcademicSession.objects.create(
            name='2028-29',
            display_name='2028-29',
            start_date=timezone.make_aware(datetime(2028, 4, 1)),
            end_date=timezone.make_aware(datetime(2029, 3, 31)),
            is_current=False,
            isActive=True,
        )

        self.student1 = Student.objects.create(student_code='SC-2027-9001', full_name='Aarav Sharma', parent_phone='9876543210')
        self.student2 = Student.objects.create(student_code='SC-2027-9002', full_name='Diya Patil', parent_phone='9876543211')
        for idx, st in enumerate((self.student1, self.student2), start=1):
            adm = StudentAdmission.objects.create(
                student=st,
                branch=self.branch,
                session=self.session_curr,
                roll_number=f'KPG-{idx}',
                standard='10th Board',
                is_active=True,
            )
            FeePlan.objects.create(
                admission=adm,
                session=self.session_curr,
                total_fees=Decimal('20000.00'),
                total_discount=Decimal('0.00'),
                net_payable=Decimal('20000.00'),
            )

    def test_modal_deduplicates_students_and_selects_unenrolled_session(self):
        resp = self.client.post(
            reverse('batch_promote_modal'),
            {'student_ids': [str(self.student1.id), str(self.student1.id), str(self.student2.id)]},
            HTTP_HX_REQUEST='true',
        )
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode('utf-8')
        self.assertEqual(html.count('Aarav Sharma'), 1)
        self.assertIn('Batch Promote Students (2 Selected)', html)
        self.assertEqual(str(resp.context['target_session'].id), str(self.session_next.id))
        self.assertIn(f'data-enrolled-sessions="{self.session_curr.id}"', html)

    def test_batch_promote_allows_multicourse_and_warns_on_same_course(self):
        from decimal import Decimal
        from .models import StudentAdmission

        # 1. Same session + DIFFERENT course (11th - CET) succeeds with unique auto-sequenced roll numbers
        r_diff = self.client.post(
            reverse('batch_promote'),
            {
                'student_ids': [str(self.student1.id), str(self.student1.id), str(self.student2.id)],
                'target_session_id': str(self.session_curr.id),
                'target_branch_id': 'KEEP',
                'target_standard': '11th - CET',
                'default_total_fees': '22000',
            },
            HTTP_HX_REQUEST='true',
        )
        self.assertEqual(r_diff.status_code, 200)
        html_diff = r_diff.content.decode('utf-8')
        self.assertIn('Batch Promotion Completed!', html_diff)
        self.assertNotIn('Same-Session / Same-Course Warning', html_diff)
        self.assertEqual(
            StudentAdmission.objects.filter(student=self.student1, session=self.session_curr).count(),
            2,
        )

        # 2. Same session + SAME course (10th Board) succeeds AND displays post-submit warning
        r_same_course = self.client.post(
            reverse('batch_promote'),
            {
                'student_ids': [str(self.student1.id)],
                'target_session_id': str(self.session_curr.id),
                'target_branch_id': 'KEEP',
                'target_standard': '10th Board',
                'default_total_fees': '20000',
            },
            HTTP_HX_REQUEST='true',
        )
        self.assertEqual(r_same_course.status_code, 200)
        html_same_course = r_same_course.content.decode('utf-8')
        self.assertIn('Batch Promotion Completed!', html_same_course)
        self.assertIn('Same-Session / Same-Course Warning', html_same_course)
        self.assertIn('Aarav Sharma', html_same_course)

        # 3. Single-student promote in same session + same course also succeeds with post-submit warning
        r_single = self.client.post(
            reverse('promote_student', args=[self.student2.id]),
            {
                'target_session_id': str(self.session_curr.id),
                'target_branch_id': str(self.branch.id),
                'target_standard': '10th Board',
                'new_total_fees': '20000',
            },
            HTTP_HX_REQUEST='true',
        )
        self.assertEqual(r_single.status_code, 200)
        html_single = r_single.content.decode('utf-8')
        self.assertIn('Student Promoted Successfully!', html_single)
        self.assertIn('already enrolled in', html_single)

        # 4. Promoting into next session creates admissions, fee plans, and installments in DB
        r_next = self.client.post(
            reverse('batch_promote'),
            {
                'student_ids': [str(self.student1.id), str(self.student2.id)],
                'target_session_id': str(self.session_next.id),
                'target_branch_id': 'KEEP',
                'target_standard': '11th - CET',
                'default_total_fees': '22000',
            },
            HTTP_HX_REQUEST='true',
        )
        self.assertEqual(r_next.status_code, 200)
        html_next = r_next.content.decode('utf-8')
        self.assertIn('Batch Promotion Completed!', html_next)
        self.assertEqual(
            StudentAdmission.objects.filter(session=self.session_next, standard='11th - CET').count(),
            2,
        )
        adm1 = StudentAdmission.objects.get(student=self.student1, session=self.session_next)
        self.assertTrue(adm1.roll_number.startswith('KPG-'))
        self.assertEqual(adm1.fee_plan.net_payable, Decimal('22000.00'))
        self.assertEqual(adm1.fee_plan.installments.count(), 1)


class MultiSessionWhatsAppDuesTests(TestCase):
    def test_receipt_and_reminder_messages_include_other_session_and_overall_dues(self):
        from datetime import datetime
        from decimal import Decimal
        from django.utils import timezone
        from .auth_utils import hash_password
        from .models import AcademicSession, Branch, FeePlan, Installment, Payment, Student, StudentAdmission, SystemSetting, User
        from .views import get_student_multi_session_dues_breakdown
        from .whatsapp import build_fee_reminder_whatsapp_message, build_receipt_whatsapp_message

        SystemSetting.objects.update_or_create(key='license_is_active', defaults={'value': 'true'})
        pw_hash, pw_salt = hash_password('pass1234')
        owner = User.objects.create(
            username='wa_owner',
            name='Owner',
            password=pw_hash,
            salt=pw_salt,
            role='CLASS_OWNER',
            is_active=True,
        )
        branch = Branch.objects.create(name='Kopargaon', code='KPG', is_active=True)
        s1 = AcademicSession.objects.create(
            name='2026-27',
            display_name='2026-27',
            start_date=timezone.make_aware(datetime(2026, 4, 1)),
            end_date=timezone.make_aware(datetime(2027, 3, 31)),
            is_current=True,
            isActive=True,
        )
        s2 = AcademicSession.objects.create(
            name='2027-28',
            display_name='2027-28',
            start_date=timezone.make_aware(datetime(2027, 4, 1)),
            end_date=timezone.make_aware(datetime(2028, 3, 31)),
            is_current=False,
            isActive=True,
        )
        student = Student.objects.create(student_code='SC-2026-1534', full_name='Rameshwar Pawar', parent_phone='9373453785')

        adm1 = StudentAdmission.objects.create(
            student=student, branch=branch, session=s1, roll_number='KPG-1', standard='Test', is_active=True
        )
        fp1 = FeePlan.objects.create(admission=adm1, session=s1, total_fees=Decimal('25000.00'), net_payable=Decimal('25000.00'))
        Installment.objects.create(fee_plan=fp1, installment_no=1, label='Session Fee', due_date=timezone.now(), amount_due=Decimal('25000.00'))
        Payment.objects.create(
            student=student, branch=branch, admission=adm1, session=s1,
            receipt_number='2026-27-KPG-REC4', total_amount=Decimal('10000.00'), payment_mode='UPI', received_by=owner, created_by=owner
        )

        adm2 = StudentAdmission.objects.create(
            student=student, branch=branch, session=s2, roll_number='KPG-1', standard='Information Technology (402)', is_active=True
        )
        fp2 = FeePlan.objects.create(admission=adm2, session=s2, total_fees=Decimal('20000.00'), net_payable=Decimal('20000.00'))
        Installment.objects.create(fee_plan=fp2, installment_no=1, label='Session Fee', due_date=timezone.now(), amount_due=Decimal('20000.00'))

        other_dues, other_total, overall_pend = get_student_multi_session_dues_breakdown(
            student, exclude_admission_id=adm1.id, current_balance=Decimal('15000.00')
        )
        self.assertEqual(other_total, Decimal('20000.00'))
        self.assertEqual(overall_pend, Decimal('35000.00'))
        self.assertEqual(len(other_dues), 1)
        self.assertEqual(other_dues[0]['standard'], 'Information Technology (402)')

        rcpt_msg = build_receipt_whatsapp_message(
            institute_name='YASH CAREER ACADEMY',
            student_name=student.full_name,
            student_code=student.student_code,
            roll_number='KPG-1',
            standard='Test',
            receipt_number='2026-27-KPG-REC4',
            total_amount=3000,
            payment_date='01-Dec-2026',
            payment_mode='UPI',
            remaining_balance=15000,
            branch_name='Kopargaon',
            session_name='2026-27',
            other_sessions_dues=other_dues,
            overall_pending=float(overall_pend),
        )
        self.assertIn('Current Session Dues (2026-27): *₹15,000*', rcpt_msg)
        self.assertIn('2027-28 (Information Technology (402)): *₹20,000*', rcpt_msg)
        self.assertIn('OVERALL PENDING FEES (ALL SESSIONS): ₹35,000', rcpt_msg)

        rem_msg = build_fee_reminder_whatsapp_message(
            institute_name='YASH CAREER ACADEMY',
            student_name=student.full_name,
            student_code=student.student_code,
            roll_number='KPG-1',
            standard='Test',
            current_pending_amount=15000,
            previous_dues_pending=float(other_total),
            overall_pending_amount=float(overall_pend),
            session_name='2026-27',
            branch_name='Kopargaon',
            other_sessions_dues=other_dues,
        )
        self.assertIn('Current Session Pending (2026-27 - Test): *₹15,000*', rem_msg)
        self.assertIn('2027-28 (Information Technology (402)): *₹20,000*', rem_msg)
        self.assertIn('TOTAL OVERALL OUTSTANDING: ₹35,000', rem_msg)


class StudentExtraChargesTests(TestCase):
    def setUp(self):
        from datetime import datetime
        from decimal import Decimal
        from django.utils import timezone
        from .auth_utils import hash_password
        from .models import AcademicSession, Branch, FeePlan, Student, StudentAdmission, SystemSetting, User

        SystemSetting.objects.update_or_create(key='license_is_active', defaults={'value': 'true'})
        pw_hash, pw_salt = hash_password('pass1234')
        self.owner = User.objects.create(
            username='ec_owner',
            name='EC Owner',
            password=pw_hash,
            salt=pw_salt,
            role='CLASS_OWNER',
            is_active=True,
        )
        session = self.client.session
        session['user_id'] = str(self.owner.id)
        session['user_role'] = 'CLASS_OWNER'
        session.save()

        self.branch = Branch.objects.create(name='Kopargaon', code='KPG', is_active=True)
        self.acad = AcademicSession.objects.create(
            name='2027-28',
            display_name='2027-28',
            start_date=timezone.make_aware(datetime(2027, 4, 1)),
            end_date=timezone.make_aware(datetime(2028, 3, 31)),
            is_current=True,
            isActive=True,
        )
        self.student = Student.objects.create(student_code='SC-2027-7001', full_name='Sneha Kulkarni', parent_phone='9876543219')
        self.adm = StudentAdmission.objects.create(
            student=self.student, branch=self.branch, session=self.acad, roll_number='KPG-10', standard='11th - CET', is_active=True
        )
        FeePlan.objects.create(admission=self.adm, session=self.acad, total_fees=Decimal('25000.00'), net_payable=Decimal('25000.00'))

    def test_zero_refresh_charge_categories_and_student_extra_charges_crud(self):
        # 1. Student profile renders Extra Charges card & Manage Charge Categories modal
        page = self.client.get(reverse('student_detail', args=[self.student.id]))
        self.assertEqual(page.status_code, 200)
        html = page.content.decode('utf-8')
        self.assertIn('Extra Charges &amp; Add-ons', html)
        self.assertIn('Manage Charge Categories', html)

        # 2. Add, edit, and duplicate-check category via AJAX API
        r_add = self.client.post(
            reverse('api_manage_extra_charge_categories'),
            data={'action': 'add', 'name': 'Study Material'},
            content_type='application/json',
        )
        self.assertEqual(r_add.status_code, 200)
        cat_id = r_add.json()['category']['id']

        r_edit = self.client.post(
            reverse('api_manage_extra_charge_categories'),
            data={'action': 'edit', 'id': cat_id, 'name': 'Books & Modules'},
            content_type='application/json',
        )
        self.assertEqual(r_edit.status_code, 200)
        self.assertEqual(r_edit.json()['category']['name'], 'Books & Modules')

        # 3. Add extra charge to student & verify official receipt + protected category & charge deletion
        r_ch = self.client.post(
            reverse('api_student_extra_charges', args=[self.student.id]),
            data={
                'action': 'add',
                'category_id': cat_id,
                'admission_id': str(self.adm.id),
                'title': 'Physics Set',
                'amount': '1200',
                'paid_amount': '500',
                'payment_mode': 'UPI',
                'reference_number': 'UTR-INIT-500',
            },
            content_type='application/json',
        )
        self.assertEqual(r_ch.status_code, 200)
        d_ch = r_ch.json()
        self.assertEqual(d_ch['summary']['total_amount'], 1200.0)
        self.assertEqual(d_ch['summary']['total_paid'], 500.0)
        self.assertEqual(d_ch['summary']['total_pending'], 700.0)
        self.assertTrue(d_ch.get('payment_id'))
        self.assertTrue(d_ch.get('receipt_number'))
        self.assertIn('profile_snapshot', d_ch)
        self.assertEqual(d_ch['profile_snapshot']['fee_summary']['net_session_fees'], 26200.0)
        self.assertEqual(d_ch['profile_snapshot']['fee_summary']['total_paid'], 500.0)
        self.assertEqual(d_ch['profile_snapshot']['fee_summary']['session_pending'], 25700.0)
        charge_id = d_ch['charges'][0]['id']
        r1_id = d_ch['payment_id']

        r_prot = self.client.post(
            reverse('api_manage_extra_charge_categories'),
            data={'action': 'delete', 'id': cat_id},
            content_type='application/json',
        )
        self.assertEqual(r_prot.status_code, 400)
        self.assertTrue(r_prot.json().get('protected'))

        # 4. Mark paid -> generates second official receipt & balance becomes 0
        r_pay = self.client.post(
            reverse('api_student_extra_charges', args=[self.student.id]),
            data={'action': 'mark_paid', 'charge_id': charge_id, 'payment_mode': 'CASH'},
            content_type='application/json',
        )
        self.assertEqual(r_pay.status_code, 200)
        d_pay = r_pay.json()
        self.assertEqual(d_pay['summary']['total_pending'], 0.0)
        self.assertEqual(d_pay['charges'][0]['status'], 'PAID')
        self.assertTrue(d_pay.get('payment_id'))
        r2_id = d_pay['payment_id']

        # 5. Financial Protection Guard blocks deleting charge with active receipts
        r_del_blocked = self.client.post(
            reverse('api_student_extra_charges', args=[self.student.id]),
            data={'action': 'delete', 'charge_id': charge_id},
            content_type='application/json',
        )
        self.assertEqual(r_del_blocked.status_code, 400)
        self.assertTrue(r_del_blocked.json().get('protected'))

        # 6. Void both official receipts -> rolls back charge paid_amount cleanly, allowing delete
        for pid in (r1_id, r2_id):
            rv = self.client.post(
                reverse('payment_receipt_void', args=[pid]),
                data={'refund_mode': 'CASH', 'reversal_reason': 'Test cleanup rollback'},
                HTTP_ACCEPT='application/json',
            )
            self.assertEqual(rv.status_code, 200)

        r_del_ch = self.client.post(
            reverse('api_student_extra_charges', args=[self.student.id]),
            data={'action': 'delete', 'charge_id': charge_id},
            content_type='application/json',
        )
        self.assertEqual(r_del_ch.status_code, 200)
        self.assertEqual(r_del_ch.json()['summary']['count'], 0)

        r_del_cat = self.client.post(
            reverse('api_manage_extra_charge_categories'),
            data={'action': 'delete', 'id': cat_id},
            content_type='application/json',
        )
        self.assertEqual(r_del_cat.status_code, 200)

    def test_student_profile_kpis_multi_session_and_legacy_unreceipted_extra_charges(self):
        """
        Verify Net Session Fees, Total Fees Paid, Session Balance Due, Overall Outstanding Dues,
        session cards, progress bar, and legacy unreceipted extra charge compatibility.
        """
        from decimal import Decimal
        from datetime import datetime
        from django.utils import timezone
        from .models import (
            AcademicSession, FeePlan, Installment, Payment, PaymentAllocation,
            ExtraChargeCategory, StudentExtraCharge, StudentAdmission,
        )

        sess_prev = AcademicSession.objects.create(
            name='2026-27',
            display_name='2026-27',
            start_date=timezone.make_aware(datetime(2026, 4, 1)),
            end_date=timezone.make_aware(datetime(2027, 3, 31)),
            is_current=False,
            isActive=True,
        )
        adm_prev = StudentAdmission.objects.create(
            student=self.student, branch=self.branch, session=sess_prev,
            roll_number='KPG-2', standard='11th - CET', is_active=True,
        )
        FeePlan.objects.create(admission=adm_prev, session=sess_prev, total_fees=Decimal('22000.00'), net_payable=Decimal('22000.00'))

        # On self.adm (2027-28, Net 25,000), pay ₹17,000 tuition -> ₹8,000 tuition due
        fp_curr = self.adm.fee_plan
        inst1 = Installment.objects.create(
            fee_plan=fp_curr, installment_no=1, label='Term 1',
            due_date=timezone.now(), amount_due=Decimal('17000.00'),
        )
        Installment.objects.create(
            fee_plan=fp_curr, installment_no=2, label='Term 2',
            due_date=timezone.now(), amount_due=Decimal('8000.00'),
        )
        tuition_rcpt = Payment.objects.create(
            student=self.student, branch=self.branch, session=self.acad, admission=self.adm,
            receipt_number='2027-28-KPG-REC1', total_amount=Decimal('17000.00'),
            extra_charge_amount=Decimal('0.00'), payment_mode='UPI',
            payment_date=timezone.now(), received_by=self.owner, created_by=self.owner,
        )
        PaymentAllocation.objects.create(payment=tuition_rcpt, installment=inst1, allocated_amount=Decimal('17000.00'))

        # Add legacy unreceipted extra charge on 2027-28: ₹500 total, ₹100 paid, ₹400 pending
        cat_books = ExtraChargeCategory.objects.create(name='Books', is_active=True)
        StudentExtraCharge.objects.create(
            student=self.student, admission=self.adm, branch=self.branch, session=self.acad,
            category=cat_books, title='Test', amount=Decimal('500.00'), paid_amount=Decimal('100.00'),
            status='PARTIAL', payment_mode='CASH', created_by=self.owner,
        )

        # Viewing 2027-28 profile: Net 25,500 | Paid 17,100 | Session Due 8,400 | Overall Due 30,400
        res = self.client.get(reverse('student_detail', args=[self.student.id]) + f'?admission_id={self.adm.id}')
        self.assertEqual(res.status_code, 200)
        fs = res.context['fee_summary']
        self.assertEqual(fs['net_session_fees'], Decimal('25500.00'))
        self.assertEqual(fs['total_paid'], Decimal('17100.00'))
        self.assertEqual(fs['session_pending'], Decimal('8400.00'))
        self.assertEqual(fs['overall_pending'], Decimal('30400.00'))
        self.assertEqual(fs['lifetime_total_fees'], Decimal('47500.00'))
        self.assertEqual(fs['lifetime_paid_fees'], Decimal('17100.00'))

        html = res.content.decode('utf-8')
        self.assertIn('₹25,500', html)
        self.assertIn('₹17,100', html)
        self.assertIn('₹8,400', html)
        self.assertIn('₹30,400', html)
        self.assertIn('openCollectExtraChargeModal', html)

        # Switching to 2026-27 keeps Overall Pending = 30,400 and shows 2026-27 pending = 22,000
        res_prev = self.client.get(reverse('student_detail', args=[self.student.id]) + f'?admission_id={adm_prev.id}')
        self.assertEqual(res_prev.status_code, 200)
        fs_prev = res_prev.context['fee_summary']
        self.assertEqual(fs_prev['net_session_fees'], Decimal('22000.00'))
        self.assertEqual(fs_prev['total_paid'], Decimal('0.00'))
        self.assertEqual(fs_prev['session_pending'], Decimal('22000.00'))
        self.assertEqual(fs_prev['overall_pending'], Decimal('30400.00'))

    def test_standard_payment_collection_scopes_modal_page_receipts_and_void_rollback(self):
        """
        End-to-end verification of:
        - Tuition cleared while Extra Charge remains pending (installment still PAID)
        - Standard Collect Fee Modal targeting specific EXTRA_CHARGE with partial & full payment
        - Overpayment rejection
        - Fee Collect Page COMBINED collection splitting tuition & extra cleanly
        - Point-in-time receipt balance, thermal & A4 print particulars
        - Quick fee search returning tuition + extra due
        - Receipt refund/void atomically rolling back extra charge & tuition without corrupting FeePlan
        - Account Statement HTML, PDF, and Excel exports reconciling with extra charges
        """
        from decimal import Decimal
        from unittest.mock import patch
        from django.utils import timezone
        from .models import (
            Installment, Payment, PaymentAllocation, ExtraChargeCategory,
            StudentExtraCharge, ExtraChargePaymentAllocation,
        )
        from .views import get_payment_point_in_time_balance

        fp = self.adm.fee_plan
        inst1 = Installment.objects.create(
            fee_plan=fp, installment_no=1, label='Full Tuition',
            due_date=timezone.now(), amount_due=Decimal('25000.00'),
        )
        tuition_rcpt = Payment.objects.create(
            student=self.student, branch=self.branch, session=self.acad, admission=self.adm,
            receipt_number='2027-28-KPG-REC10', total_amount=Decimal('25000.00'),
            extra_charge_amount=Decimal('0.00'), payment_mode='CASH',
            payment_date=timezone.now(), received_by=self.owner, created_by=self.owner,
        )
        PaymentAllocation.objects.create(payment=tuition_rcpt, installment=inst1, allocated_amount=Decimal('25000.00'))

        cat_books = ExtraChargeCategory.objects.create(name='Books', is_active=True)
        cat_lab = ExtraChargeCategory.objects.create(name='Lab Fee', is_active=True)
        ch_books = StudentExtraCharge.objects.create(
            student=self.student, admission=self.adm, branch=self.branch, session=self.acad,
            category=cat_books, title='NEET Kit', amount=Decimal('500.00'),
            paid_amount=Decimal('100.00'), status='PARTIAL', created_by=self.owner,
        )
        ch_lab = StudentExtraCharge.objects.create(
            student=self.student, admission=self.adm, branch=self.branch, session=self.acad,
            category=cat_lab, title='Chemistry Lab', amount=Decimal('1000.00'),
            paid_amount=Decimal('0.00'), status='PENDING', created_by=self.owner,
        )

        # Installment 1 stays cleared even though extra charges total ₹1,400 pending
        detail = self.client.get(reverse('student_detail', args=[self.student.id]))
        self.assertEqual(detail.status_code, 200)
        self.assertTrue(detail.context['installments_data'][0]['is_cleared'])
        self.assertEqual(detail.context['fee_summary']['tuition_pending'], Decimal('0.00'))
        self.assertEqual(detail.context['fee_summary']['session_extra_pending'], Decimal('1400.00'))

        # Fee search API returns ₹1400 due
        search_res = self.client.get(reverse('api_students_fee_search') + '?q=Sneha')
        self.assertEqual(search_res.status_code, 200)
        self.assertIn('₹1400', search_res.content.decode('utf-8'))

        # Collect Fee Modal GET targeting ch_books opens even though tuition is 0
        m_get = self.client.get(
            reverse('collect_fee_modal', args=[self.student.id]) + f'?admission_id={self.adm.id}&scope=EXTRA_CHARGE&extra_charge_id={ch_books.id}'
        )
        self.assertEqual(m_get.status_code, 200)
        self.assertEqual(m_get.context['payment_scope'], 'EXTRA_CHARGE')
        self.assertEqual(m_get.context['combined_pending'], Decimal('1400.00'))

        with patch('MyApp.views.dispatch_whatsapp_message', return_value={'success': False}):
            # Overpayment check on specific extra charge (400.01 > 400.00)
            m_over = self.client.post(
                reverse('collect_fee_modal', args=[self.student.id]),
                {
                    'admission_id': str(self.adm.id),
                    'payment_scope': 'EXTRA_CHARGE',
                    'extra_charge_id': str(ch_books.id),
                    'amount': '400.01',
                    'payment_mode': 'UPI',
                },
            )
            self.assertEqual(m_over.status_code, 200)
            self.assertIn('form_error', m_over.context)

            # Partial collection ₹250 via Collect Fee Modal with UPI & UTR
            m_ok = self.client.post(
                reverse('collect_fee_modal', args=[self.student.id]),
                {
                    'admission_id': str(self.adm.id),
                    'payment_scope': 'EXTRA_CHARGE',
                    'extra_charge_id': str(ch_books.id),
                    'amount': '250',
                    'payment_mode': 'UPI',
                    'reference_number': 'UTR-BOOK-250',
                },
            )
            self.assertEqual(m_ok.status_code, 200)
            self.assertTrue(m_ok.context.get('success'))

        ch_books.refresh_from_db()
        self.assertEqual(ch_books.paid_amount, Decimal('350.00'))
        self.assertEqual(ch_books.status, 'PARTIAL')
        p_book = Payment.objects.get(reference_number='UTR-BOOK-250')
        self.assertEqual(p_book.extra_charge_amount, Decimal('250.00'))
        self.assertEqual(p_book.tuition_amount, Decimal('0.00'))
        self.assertEqual(get_payment_point_in_time_balance(p_book), Decimal('1150.00'))
        self.assertEqual(ExtraChargePaymentAllocation.objects.filter(payment=p_book).count(), 1)

        # Receipt modal & print pages include Category — Description directly without 'Extra Charge / Add-on:' prefix
        rm_res = self.client.get(reverse('payment_receipt_modal', args=[p_book.id]))
        self.assertEqual(rm_res.status_code, 200)
        rm_html = rm_res.content.decode('utf-8')
        self.assertIn('Books — NEET Kit', rm_html)
        self.assertNotIn('Extra Charge / Add-on:', rm_html)

        rp_res = self.client.get(reverse('payment_receipt_print', args=[p_book.id]) + '?format=a4_dual')
        self.assertEqual(rp_res.status_code, 200)
        rp_html = rp_res.content.decode('utf-8')
        self.assertIn('Books — NEET Kit', rp_html)
        self.assertNotIn('Extra Charge / Add-on:', rp_html)

        # Account Statement HTML, PDF, and Excel reconcile cleanly with extra charges
        stmt_html = self.client.get(reverse('student_statement', args=[self.student.id]))
        self.assertEqual(stmt_html.status_code, 200)
        self.assertIn('Extra Charges', stmt_html.content.decode('utf-8'))
        self.assertEqual(stmt_html.context['lifetime_summary']['agreed_fees'], Decimal('26500.00'))
        self.assertEqual(stmt_html.context['lifetime_summary']['paid_fees'], Decimal('25350.00'))
        self.assertEqual(stmt_html.context['lifetime_summary']['pending_fees'], Decimal('1150.00'))

        stmt_pdf = self.client.get(reverse('student_statement_pdf', args=[self.student.id]))
        self.assertEqual(stmt_pdf.status_code, 200)
        self.assertTrue(stmt_pdf.content.startswith(b'%PDF'))

        stmt_xlsx = self.client.get(reverse('student_statement_excel', args=[self.student.id]))
        self.assertEqual(stmt_xlsx.status_code, 200)
        self.assertEqual(stmt_xlsx['Content-Type'], 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        self.assertTrue(stmt_xlsx.content.startswith(b'PK'))

        # Combined payment via fee_collect page (add extra tuition ₹1,000 + collect ₹1,500 combined -> ₹1,000 tuition + ₹150 Books + ₹350 Lab)
        fp.total_fees = Decimal('26000.00')
        fp.net_payable = Decimal('26000.00')
        fp.save()
        with patch('MyApp.views.dispatch_whatsapp_message', return_value={'success': False}):
            fc_res = self.client.post(
                reverse('fee_collect'),
                {
                    'action': 'collect_payment',
                    'student_id': str(self.student.id),
                    'target_type': 'ADMISSION',
                    'admission_id': str(self.adm.id),
                    'payment_scope': 'COMBINED',
                    'amount': '1500',
                    'payment_mode': 'BANK_TRANSFER',
                    'reference_number': 'NEFT-COMB-1500',
                },
            )
            self.assertEqual(fc_res.status_code, 302)

        p_comb = Payment.objects.get(reference_number='NEFT-COMB-1500')
        self.assertEqual(p_comb.tuition_amount, Decimal('1000.00'))
        self.assertEqual(p_comb.extra_charge_amount, Decimal('500.00'))
        ch_books.refresh_from_db()
        ch_lab.refresh_from_db()
        self.assertEqual(ch_books.paid_amount, Decimal('500.00'))
        self.assertEqual(ch_books.status, 'PAID')
        self.assertEqual(ch_lab.paid_amount, Decimal('350.00'))
        self.assertEqual(ch_lab.status, 'PARTIAL')

        # Refund combined receipt via Student Profile -> rolls back Books to 350, Lab to 0, Tuition pending to 1000
        rev_res = self.client.post(
            reverse('student_detail', args=[self.student.id]),
            {
                'action': 'refund_payment',
                'payment_id': str(p_comb.id),
                'refund_mode': 'CASH',
                'reversal_reason': 'Incorrect NEFT entry',
            },
        )
        self.assertEqual(rev_res.status_code, 302)
        p_comb.refresh_from_db()
        ch_books.refresh_from_db()
        ch_lab.refresh_from_db()
        self.assertTrue(p_comb.is_reversed)
        self.assertEqual(ch_books.paid_amount, Decimal('350.00'))
        self.assertEqual(ch_books.status, 'PARTIAL')
        self.assertEqual(ch_lab.paid_amount, Decimal('0.00'))
        self.assertEqual(ch_lab.status, 'PENDING')

        after_rev = self.client.get(reverse('student_detail', args=[self.student.id]))
        self.assertEqual(after_rev.context['fee_summary']['tuition_pending'], Decimal('1000.00'))
        self.assertEqual(after_rev.context['fee_summary']['session_extra_pending'], Decimal('1150.00'))
        self.assertEqual(after_rev.context['fee_summary']['session_pending'], Decimal('2150.00'))

        # Edit extra charge via zero-refresh API -> updates KPIs cleanly and prevents lowering below paid
        r_edit_bad = self.client.post(
            reverse('api_student_extra_charges', args=[self.student.id]),
            data={'action': 'edit', 'charge_id': str(ch_books.id), 'amount': '200'},
            content_type='application/json',
        )
        self.assertEqual(r_edit_bad.status_code, 400)

        r_edit_ok = self.client.post(
            reverse('api_student_extra_charges', args=[self.student.id]),
            data={'action': 'edit', 'charge_id': str(ch_books.id), 'amount': '600', 'title': 'NEET Kit Updated'},
            content_type='application/json',
        )
        self.assertEqual(r_edit_ok.status_code, 200)
        snap = r_edit_ok.json()['profile_snapshot']['fee_summary']
        self.assertEqual(snap['session_extra_pending'], 1250.0)
        self.assertEqual(snap['session_pending'], 2250.0)
        self.assertEqual(snap['net_session_fees'], 27600.0)

        # Verify Tuition Fees Dues & Reports remain strictly uncorrupted by extra charge collections
        dues_res = self.client.get(reverse('fees_dues'))
        self.assertEqual(dues_res.status_code, 200)
        reports_res = self.client.get(reverse('financial_reports'))
        self.assertEqual(reports_res.status_code, 200)
        students_res = self.client.get(reverse('students_list'))
        self.assertEqual(students_res.status_code, 200)


class ExtraChargeReportingSuiteTests(TestCase):
    def setUp(self):
        import datetime as dt
        from decimal import Decimal
        from django.core.cache import cache
        from django.utils import timezone
        from .auth_utils import hash_password
        from .models import (
            AcademicSession, Branch, Course, ExtraChargeCategory,
            ExtraChargePaymentAllocation, FeePlan, Installment, Payment,
            PaymentAllocation, Student, StudentAdmission, StudentExtraCharge,
            SystemSetting, User,
        )

        cache.clear()
        SystemSetting.objects.update_or_create(key='license_is_active', defaults={'value': 'true'})
        SystemSetting.objects.update_or_create(key='license_expiry_date', defaults={'value': '2030-01-01'})

        pw_hash, pw_salt = hash_password('pass1234')
        self.owner = User.objects.create(
            username='rpt_owner',
            name='Report Owner',
            password=pw_hash,
            salt=pw_salt,
            role='CLASS_OWNER',
            is_active=True,
        )
        session = self.client.session
        session['user_id'] = str(self.owner.id)
        session['user_role'] = 'CLASS_OWNER'
        session.save()

        today = timezone.localtime().date()
        self.branch = Branch.objects.create(name='Vaijapur Main', code='VJP', is_active=True)
        self.course = Course.objects.create(name='11th - CET', is_active=True, sort_order=1)
        self.acad = AcademicSession.objects.create(
            name=f'{today.year}-{str(today.year + 1)[-2:]}',
            display_name=f'{today.year}-{str(today.year + 1)[-2:]}',
            start_date=timezone.make_aware(dt.datetime(today.year, 1, 1)),
            end_date=timezone.make_aware(dt.datetime(today.year, 12, 31, 23, 59)),
            is_current=True,
            isActive=True,
        )

        # Student A: Tuition 10,000 (Paid 5,000 receipt + Combined 3,000 receipt [= 2,500 tuition + 500 extra]) -> Tuition Paid 7,500, Tuition Pending 2,500
        # Extra Charges on Student A:
        #   1) Books 500 (Paid via combined receipt -> receipted)
        #   2) Lab Kit 1,000 (Paid 200 legacy unreceipted, 800 pending)
        self.s1 = Student.objects.create(student_code='SC-RPT-1', full_name='Aarav Deshmukh', parent_phone='9800000001')
        self.adm1 = StudentAdmission.objects.create(
            student=self.s1, branch=self.branch, session=self.acad,
            roll_number='VJP-1', standard='11th - CET', is_active=True,
        )
        self.fp1 = FeePlan.objects.create(
            admission=self.adm1, session=self.acad,
            total_fees=Decimal('10000.00'), net_payable=Decimal('10000.00'), created_by=self.owner,
        )
        self.inst1 = Installment.objects.create(
            fee_plan=self.fp1, installment_no=1, label='Term 1',
            due_date=timezone.now(), amount_due=Decimal('10000.00'),
        )

        self.cat_books = ExtraChargeCategory.objects.create(name='Books', is_active=True)
        self.cat_lab = ExtraChargeCategory.objects.create(name='Lab Fee', is_active=True)

        self.ch_books = StudentExtraCharge.objects.create(
            student=self.s1, admission=self.adm1, branch=self.branch, session=self.acad,
            category=self.cat_books, title='CET Book Set', amount=Decimal('500.00'),
            paid_amount=Decimal('500.00'), status='PAID', payment_mode='UPI', created_by=self.owner,
        )
        self.ch_lab = StudentExtraCharge.objects.create(
            student=self.s1, admission=self.adm1, branch=self.branch, session=self.acad,
            category=self.cat_lab, title='Lab Manual', amount=Decimal('1000.00'),
            paid_amount=Decimal('200.00'), status='PARTIAL', payment_mode='CASH', created_by=self.owner,
        )

        # Receipt 1: Pure Tuition 5,000 CASH
        self.p_tuition = Payment.objects.create(
            student=self.s1, branch=self.branch, session=self.acad, admission=self.adm1,
            receipt_number='RPT-TUI-1', total_amount=Decimal('5000.00'),
            extra_charge_amount=Decimal('0.00'), payment_mode='CASH',
            payment_date=timezone.now(), received_by=self.owner, created_by=self.owner,
        )
        PaymentAllocation.objects.create(payment=self.p_tuition, installment=self.inst1, allocated_amount=Decimal('5000.00'))

        # Receipt 2: Combined 3,000 UPI (2,500 Tuition + 500 Books Extra)
        self.p_comb = Payment.objects.create(
            student=self.s1, branch=self.branch, session=self.acad, admission=self.adm1,
            receipt_number='RPT-CMB-2', total_amount=Decimal('3000.00'),
            extra_charge_amount=Decimal('500.00'), payment_mode='UPI',
            payment_date=timezone.now(), received_by=self.owner, created_by=self.owner,
        )
        PaymentAllocation.objects.create(payment=self.p_comb, installment=self.inst1, allocated_amount=Decimal('2500.00'))
        ExtraChargePaymentAllocation.objects.create(
            payment=self.p_comb, extra_charge=self.ch_books,
            charge_label='Books - CET Book Set', allocated_amount=Decimal('500.00'),
        )

        # Student B: Tuition completely PAID (4,000), but has unpaid Extra Charge ID Card (300)
        self.s2 = Student.objects.create(student_code='SC-RPT-2', full_name='Meera Joshi', parent_phone='9800000002')
        self.adm2 = StudentAdmission.objects.create(
            student=self.s2, branch=self.branch, session=self.acad,
            roll_number='VJP-2', standard='11th - CET', is_active=True,
        )
        self.fp2 = FeePlan.objects.create(
            admission=self.adm2, session=self.acad,
            total_fees=Decimal('4000.00'), net_payable=Decimal('4000.00'), created_by=self.owner,
        )
        self.inst2 = Installment.objects.create(
            fee_plan=self.fp2, installment_no=1, label='Full Tuition',
            due_date=timezone.now(), amount_due=Decimal('4000.00'),
        )
        self.p_s2 = Payment.objects.create(
            student=self.s2, branch=self.branch, session=self.acad, admission=self.adm2,
            receipt_number='RPT-S2-3', total_amount=Decimal('4000.00'),
            extra_charge_amount=Decimal('0.00'), payment_mode='CASH',
            payment_date=timezone.now(), received_by=self.owner, created_by=self.owner,
        )
        PaymentAllocation.objects.create(payment=self.p_s2, installment=self.inst2, allocated_amount=Decimal('4000.00'))
        self.ch_idcard = StudentExtraCharge.objects.create(
            student=self.s2, admission=self.adm2, branch=self.branch, session=self.acad,
            category=self.cat_books, title='ID & Locker Card', amount=Decimal('300.00'),
            paid_amount=Decimal('0.00'), status='PENDING', created_by=self.owner,
        )

    def tearDown(self):
        from django.core.cache import cache
        cache.clear()

    def test_dashboard_and_cache_signals_with_extra_charges(self):
        from decimal import Decimal
        from .cache_utils import get_namespace_version
        from .models import StudentExtraCharge

        # Expected Totals:
        # Tuition Agreed = 10,000 + 4,000 = 14,000
        # Extra Agreed   = 500 + 1,000 + 300 = 1,800
        # Combined Agreed = 15,800
        # Tuition Paid = 5,000 + 2,500 + 4,000 = 11,500
        # Extra Paid   = 500 (receipted) + 200 (legacy) = 700
        # Combined Paid = 12,200
        # Tuition Pending = 2,500; Extra Pending = 1,100; Combined Pending = 3,600
        dash = self.client.get(reverse('dashboard') + f'?session_id={self.acad.id}')
        self.assertEqual(dash.status_code, 200)
        ss = dash.context['session_stats']
        self.assertEqual(ss['tuition_expected'], Decimal('14000.00'))
        self.assertEqual(ss['extra_expected'], Decimal('1800.00'))
        self.assertEqual(ss['total_expected_fees'], Decimal('15800.00'))
        self.assertEqual(ss['total_collected_fees'], Decimal('12200.00'))
        self.assertEqual(ss['total_pending_fees'], Decimal('3600.00'))

        # Verify cache namespace versions bump automatically when extra charge changes
        v_reports_before = get_namespace_version('reports')
        v_dues_before = get_namespace_version('dues')
        StudentExtraCharge.objects.create(
            student=self.s2, admission=self.adm2, branch=self.branch, session=self.acad,
            category=self.cat_lab, title='Extra Mock Test', amount=Decimal('100.00'),
            paid_amount=Decimal('0.00'), status='PENDING', created_by=self.owner,
        )
        self.assertGreater(get_namespace_version('reports'), v_reports_before)
        self.assertGreater(get_namespace_version('dues'), v_dues_before)

    def test_financial_reports_suite_heads_and_extra_charges_tab_and_exports(self):
        import io
        from openpyxl import load_workbook

        # 1. SESSION_AUDIT COMBINED
        res_comb = self.client.get(reverse('api_session_audit') + f'?session_id={self.acad.id}&head=COMBINED')
        self.assertEqual(res_comb.status_code, 200)
        d_comb = res_comb.json()
        self.assertEqual(float(d_comb['summary']['totalFeesAgreed']), 15800.0)
        self.assertEqual(float(d_comb['summary']['totalCollections']), 12200.0)
        self.assertEqual(float(d_comb['summary']['totalPendingDues']), 3600.0)
        self.assertEqual(float(d_comb['summary']['tuitionAgreed']), 14000.0)
        self.assertEqual(float(d_comb['summary']['extraAgreed']), 1800.0)

        # 2. SESSION_AUDIT TUITION ONLY
        res_tui = self.client.get(reverse('api_session_audit') + f'?session_id={self.acad.id}&head=TUITION')
        self.assertEqual(res_tui.status_code, 200)
        d_tui = res_tui.json()
        self.assertEqual(float(d_tui['summary']['totalFeesAgreed']), 14000.0)
        self.assertEqual(float(d_tui['summary']['totalCollections']), 11500.0)
        self.assertEqual(float(d_tui['summary']['totalPendingDues']), 2500.0)

        # 3. SESSION_AUDIT EXTRA ONLY
        res_ext = self.client.get(reverse('api_session_audit') + f'?session_id={self.acad.id}&head=EXTRA')
        self.assertEqual(res_ext.status_code, 200)
        d_ext = res_ext.json()
        self.assertEqual(float(d_ext['summary']['totalFeesAgreed']), 1800.0)
        self.assertEqual(float(d_ext['summary']['totalCollections']), 700.0)
        self.assertEqual(float(d_ext['summary']['totalPendingDues']), 1100.0)

        # 4. Simplified UI labels & Excel/PDF exports for SESSION_AUDIT
        aud_page = self.client.get(reverse('financial_reports') + f'?tab=SESSION_AUDIT&session_id={self.acad.id}&head=COMBINED')
        self.assertEqual(aud_page.status_code, 200)
        aud_html = aud_page.content.decode('utf-8')
        for expected_lbl in ('Fees Collected', 'Fees Pending', 'Net Income', 'Collection %'):
            self.assertIn(expected_lbl, aud_html)
        for old_lbl in ('Realized Fees', 'Net Operating Surplus', 'Collection Rate'):
            self.assertNotIn(old_lbl, aud_html)

        ex_aud = self.client.get(reverse('financial_reports') + f'?tab=SESSION_AUDIT&session_id={self.acad.id}&head=COMBINED&export=excel')
        self.assertEqual(ex_aud.status_code, 200)
        self.assertTrue(ex_aud.content.startswith(b'PK'))
        wb_aud = load_workbook(io.BytesIO(ex_aud.content))
        ws1_hdrs = [wb_aud.worksheets[0].cell(row=4, column=c).value for c in range(1, wb_aud.worksheets[0].max_column + 1)]
        self.assertIn('Fees Collected (Rs.)', ws1_hdrs)
        self.assertIn('Fees Pending (Rs.)', ws1_hdrs)
        self.assertIn('Net Income (Rs.)', ws1_hdrs)
        self.assertIn('Collection %', ws1_hdrs)
        self.assertEqual(wb_aud.worksheets[1].title, 'Course Breakdown')
        self.assertIn('Extra Charges', wb_aud.sheetnames)

        pdf_aud = self.client.get(reverse('financial_reports') + f'?tab=SESSION_AUDIT&session_id={self.acad.id}&head=EXTRA&export=pdf')
        self.assertEqual(pdf_aud.status_code, 200)
        self.assertTrue(pdf_aud.content.startswith(b'%PDF'))

        # 5. PAYMENT_MODES under COMBINED, TUITION, EXTRA + exports
        pm_comb = self.client.get(reverse('api_payment_modes') + f'?session_id={self.acad.id}&head=COMBINED').json()
        self.assertEqual(float(pm_comb['totalCollected']), 12000.0)  # Receipted: 5000 + 3000 + 4000 = 12,000
        pm_ext = self.client.get(reverse('api_payment_modes') + f'?session_id={self.acad.id}&head=EXTRA').json()
        self.assertEqual(float(pm_ext['totalCollected']), 500.0)
        pm_tui = self.client.get(reverse('api_payment_modes') + f'?session_id={self.acad.id}&head=TUITION').json()
        self.assertEqual(float(pm_tui['totalCollected']), 11500.0)
        pm_pdf = self.client.get(reverse('financial_reports') + f'?tab=PAYMENT_MODES&session_id={self.acad.id}&head=EXTRA&export=pdf')
        self.assertTrue(pm_pdf.content.startswith(b'%PDF'))

        # 6. EXTRA_CHARGES Tab (HTML, Pending filter, Excel, PDF)
        ec_html = self.client.get(reverse('financial_reports') + f'?tab=EXTRA_CHARGES&session_id={self.acad.id}')
        self.assertEqual(ec_html.status_code, 200)
        self.assertIn('CET Book Set', ec_html.content.decode('utf-8'))
        ec_pend = self.client.get(reverse('financial_reports') + f'?tab=EXTRA_CHARGES&session_id={self.acad.id}&ec_status=PENDING')
        ec_pend_txt = ec_pend.content.decode('utf-8')
        self.assertIn('Lab Manual', ec_pend_txt)
        self.assertNotIn('CET Book Set', ec_pend_txt)
        ec_xlsx = self.client.get(reverse('financial_reports') + f'?tab=EXTRA_CHARGES&session_id={self.acad.id}&export=excel')
        self.assertTrue(ec_xlsx.content.startswith(b'PK'))
        wb_ec = load_workbook(io.BytesIO(ec_xlsx.content))
        self.assertEqual(wb_ec.sheetnames, ['Category Summary', 'Extra Charges Ledger', 'Pending Extra Dues'])
        ec_pdf = self.client.get(reverse('financial_reports') + f'?tab=EXTRA_CHARGES&session_id={self.acad.id}&export=pdf')
        self.assertTrue(ec_pdf.content.startswith(b'%PDF'))

    def test_daily_and_user_reports_head_filtering_and_exports(self):
        import io
        from openpyxl import load_workbook

        # 1. Day Book (today: 5000 + 3000 + 4000 = 12,000 combined; 11,500 tuition; 500 extra)
        day_comb = self.client.get(reverse('api_reports_statement') + f'?preset=today&session_id={self.acad.id}&head=COMBINED')
        self.assertEqual(day_comb.status_code, 200)
        ds = day_comb.json()['summary']
        self.assertEqual(float(ds['totalCollections']), 12000.0)
        self.assertEqual(float(ds['tuitionCollections']), 11500.0)
        self.assertEqual(float(ds['extraCollections']), 500.0)

        day_tui = self.client.get(reverse('api_reports_statement') + f'?preset=today&session_id={self.acad.id}&head=TUITION').json()
        self.assertEqual(float(day_tui['summary']['totalCollections']), 11500.0)
        self.assertEqual(day_tui['summary']['collectionsCount'], 3)

        day_ext = self.client.get(reverse('api_reports_statement') + f'?preset=today&session_id={self.acad.id}&head=EXTRA').json()
        self.assertEqual(float(day_ext['summary']['totalCollections']), 500.0)
        self.assertEqual(day_ext['summary']['collectionsCount'], 1)

        day_xlsx = self.client.get(reverse('daily_reports') + f'?preset=today&session_id={self.acad.id}&head=COMBINED&export=excel')
        self.assertTrue(day_xlsx.content.startswith(b'PK'))
        wb_day = load_workbook(io.BytesIO(day_xlsx.content))
        ws_day_col = wb_day['Fee Collections']
        hdr_vals = [ws_day_col.cell(row=4, column=c).value for c in range(1, ws_day_col.max_column + 1)]
        self.assertIn('Fee Head & Details', hdr_vals)

        day_pdf = self.client.get(reverse('daily_reports') + f'?preset=today&session_id={self.acad.id}&head=EXTRA&export=pdf')
        self.assertTrue(day_pdf.content.startswith(b'%PDF'))

        # 2. User Activity Audit Report
        u_ext = self.client.get(reverse('user_report') + f'?preset=today&user_id={self.owner.id}&head=EXTRA')
        self.assertEqual(u_ext.status_code, 200)
        self.assertEqual(float(u_ext.context['report']['summary']['total_collected']), 500.0)

        u_tab = self.client.get(reverse('user_report') + f'?preset=today&user_id={self.owner.id}&tab=EXTRA_CHARGES')
        self.assertEqual(u_tab.status_code, 200)
        u_html = u_tab.content.decode('utf-8')
        self.assertIn('Lab Manual', u_html)
        self.assertIn('ID &amp; Locker Card', u_html)

        u_xlsx = self.client.get(reverse('user_report') + f'?preset=today&user_id={self.owner.id}&head=COMBINED&export=excel')
        self.assertTrue(u_xlsx.content.startswith(b'PK'))
        wb_u = load_workbook(io.BytesIO(u_xlsx.content))
        ws_u_col = wb_u['Fee Collections']
        self.assertEqual(ws_u_col.cell(row=4, column=11).value, 'Amount Paid (Rs.)')
        self.assertEqual(ws_u_col.cell(row=ws_u_col.max_row, column=11).value, 12000.0)
        self.assertIn('Extra Charges', wb_u.sheetnames)

        u_pdf = self.client.get(reverse('user_report') + f'?preset=today&user_id={self.owner.id}&head=COMBINED&export=pdf')
        self.assertTrue(u_pdf.content.startswith(b'%PDF'))

    def test_dues_register_receipts_history_and_students_directory_extra_charges(self):
        import io
        from decimal import Decimal
        from openpyxl import load_workbook

        # 1. Dues Register: ALL includes Tuition (2,500) + Lab (800) + ID Card (300) = 3,600
        dues_all = self.client.get(reverse('fees_dues') + f'?session_id={self.acad.id}&due_head=ALL')
        self.assertEqual(dues_all.status_code, 200)
        self.assertEqual(dues_all.context['kpis']['total_pending_amount'], Decimal('3600.00'))
        self.assertEqual(dues_all.context['kpis']['extra_pending_amount'], Decimal('1100.00'))

        # Tuition-only hides ID Card & Lab Extra Charges
        dues_tui = self.client.get(reverse('fees_dues') + f'?session_id={self.acad.id}&due_head=TUITION')
        tui_txt = dues_tui.content.decode('utf-8')
        self.assertEqual(dues_tui.context['kpis']['total_pending_amount'], Decimal('2500.00'))
        self.assertNotIn('ID &amp; Locker Card', tui_txt)

        # Extra-only surfaces tuition-cleared Student B (Meera) & Student A's Lab Manual
        dues_ext = self.client.get(reverse('fees_dues') + f'?session_id={self.acad.id}&due_head=EXTRA')
        ext_txt = dues_ext.content.decode('utf-8')
        self.assertEqual(dues_ext.context['kpis']['total_pending_amount'], Decimal('1100.00'))
        self.assertIn('Meera Joshi', ext_txt)
        self.assertIn('ID &amp; Locker Card', ext_txt)
        self.assertIn('Lab Manual', ext_txt)
        self.assertIn('scope=EXTRA_CHARGE&extra_charge_id=', ext_txt)

        dues_xlsx = self.client.get(reverse('fees_dues') + f'?session_id={self.acad.id}&due_head=EXTRA&export=excel')
        self.assertTrue(dues_xlsx.content.startswith(b'PK'))
        dues_pdf = self.client.get(reverse('fees_dues') + f'?session_id={self.acad.id}&due_head=EXTRA&export=pdf')
        self.assertTrue(dues_pdf.content.startswith(b'%PDF'))

        # 2. Receipts History: head filtering & exports
        hist_ext = self.client.get(reverse('fee_collect') + f'?tab=history&session_id={self.acad.id}&head=EXTRA')
        self.assertEqual(hist_ext.status_code, 200)
        self.assertEqual(hist_ext.context['kpis']['total_collected'], Decimal('500.00'))
        hist_tui = self.client.get(reverse('fee_collect') + f'?tab=history&session_id={self.acad.id}&head=TUITION')
        self.assertEqual(hist_tui.context['kpis']['total_collected'], Decimal('11500.00'))
        hist_cmb = self.client.get(reverse('fee_collect') + f'?tab=history&session_id={self.acad.id}&head=COMBINED')
        self.assertEqual(hist_cmb.context['kpis']['total_collected'], Decimal('3000.00'))
        hist_xlsx = self.client.get(reverse('fee_collect') + f'?tab=history&session_id={self.acad.id}&head=EXTRA&export=excel')
        self.assertTrue(hist_xlsx.content.startswith(b'PK'))
        wb_h = load_workbook(io.BytesIO(hist_xlsx.content))
        self.assertIn('Fee Head & Details', [wb_h.active.cell(row=4, column=c).value for c in range(1, wb_h.active.max_column + 1)])
        hist_pdf = self.client.get(reverse('fee_collect') + f'?tab=history&session_id={self.acad.id}&head=EXTRA&export=pdf')
        self.assertTrue(hist_pdf.content.startswith(b'%PDF'))

        # 3. Student Directory: combined Agreed / Paid / Pending & fee_status=PARTIAL catches Meera Joshi
        st_res = self.client.get(reverse('students_list') + f'?session_id={self.acad.id}')
        self.assertEqual(st_res.status_code, 200)
        m = st_res.context['metrics']
        self.assertEqual(m['total_session_fees'], Decimal('15800.00'))
        self.assertEqual(m['total_session_paid'], Decimal('12200.00'))
        self.assertEqual(m['total_session_pending'], Decimal('3600.00'))
        self.assertEqual(m['total_overall_pending'], Decimal('3600.00'))

        # Meera Joshi (4,000 paid of 4,300 combined) must appear under PARTIAL & HAS_DUES, NOT PAID
        st_partial = self.client.get(reverse('students_list') + f'?session_id={self.acad.id}&fee_status=PARTIAL')
        self.assertIn('Meera Joshi', st_partial.content.decode('utf-8'))
        st_paid = self.client.get(reverse('students_list') + f'?session_id={self.acad.id}&fee_status=PAID')
        self.assertNotIn('Meera Joshi', st_paid.content.decode('utf-8'))
        st_xlsx = self.client.get(reverse('students_list') + f'?session_id={self.acad.id}&export=excel')
        self.assertTrue(st_xlsx.content.startswith(b'PK'))
        st_pdf = self.client.get(reverse('students_list') + f'?session_id={self.acad.id}&export=pdf')
        self.assertTrue(st_pdf.content.startswith(b'%PDF'))

    def test_dues_register_view_modes_prior_dues_modal_guard_whatsapp_and_exports(self):
        import datetime as dt
        import io
        import re
        from decimal import Decimal
        from django.utils import timezone
        from openpyxl import load_workbook
        from .models import AcademicSession, PreviousSessionDue
        from .whatsapp import build_fee_reminder_whatsapp_message

        today = timezone.localtime().date()

        # 1. INDIVIDUAL vs COMBINED view modes under due_head=ALL
        ind_res = self.client.get(reverse('fees_dues') + f'?session_id={self.acad.id}&view_mode=INDIVIDUAL&due_head=ALL')
        self.assertEqual(ind_res.status_code, 200)
        self.assertEqual(ind_res.context['filters']['view_mode'], 'INDIVIDUAL')
        self.assertEqual(len(ind_res.context['dues']), 3)
        self.assertEqual(ind_res.context['kpis']['total_pending_amount'], Decimal('3600.00'))

        cmb_res = self.client.get(reverse('fees_dues') + f'?session_id={self.acad.id}&view_mode=COMBINED&due_head=ALL')
        self.assertEqual(cmb_res.status_code, 200)
        cmb_html = cmb_res.content.decode('utf-8')
        self.assertEqual(cmb_res.context['filters']['view_mode'], 'COMBINED')
        self.assertEqual(len(cmb_res.context['dues']), 2)
        self.assertEqual(cmb_res.context['kpis']['total_pending_amount'], Decimal('3600.00'))
        self.assertEqual(cmb_res.context['kpis']['tuition_pending_amount'], Decimal('2500.00'))
        self.assertEqual(cmb_res.context['kpis']['extra_pending_amount'], Decimal('1100.00'))
        self.assertIn('Student-Wise Combined', cmb_html)
        self.assertIn('Combined Due', cmb_html)
        self.assertIn('openDuesCollectModal', cmb_html)

        rows_by_stu = {row['student_id']: row for row in cmb_res.context['dues']}
        aarav_row = rows_by_stu[self.s1.id]
        meera_row = rows_by_stu[self.s2.id]
        self.assertAlmostEqual(aarav_row['balance_remaining'], 3300.0)
        self.assertAlmostEqual(aarav_row['tuition_part_balance'], 2500.0)
        self.assertAlmostEqual(aarav_row['extra_part_balance'], 800.0)
        self.assertEqual(aarav_row['items_count'], 2)
        self.assertEqual(aarav_row['collect_scope'], 'COMBINED')
        self.assertAlmostEqual(meera_row['balance_remaining'], 300.0)
        self.assertAlmostEqual(meera_row['extra_part_balance'], 300.0)
        self.assertEqual(meera_row['collect_scope'], 'EXTRA_CHARGE')

        # 2. COMBINED + due_head filtering, search, and feeHead sorting
        cmb_tui = self.client.get(reverse('fees_dues') + f'?session_id={self.acad.id}&view_mode=COMBINED&due_head=TUITION')
        self.assertEqual(len(cmb_tui.context['dues']), 1)
        self.assertEqual(cmb_tui.context['kpis']['total_pending_amount'], Decimal('2500.00'))

        cmb_ext = self.client.get(reverse('fees_dues') + f'?session_id={self.acad.id}&view_mode=COMBINED&due_head=EXTRA')
        self.assertEqual(len(cmb_ext.context['dues']), 2)
        self.assertEqual(cmb_ext.context['kpis']['total_pending_amount'], Decimal('1100.00'))

        cmb_search = self.client.get(
            reverse('fees_dues') + f'?session_id={self.acad.id}&view_mode=COMBINED&due_head=ALL&q=Manual&sort=feeHead&dir=asc'
        )
        self.assertEqual(cmb_search.status_code, 200)
        self.assertEqual(len(cmb_search.context['dues']), 1)
        self.assertEqual(cmb_search.context['dues'][0]['student_id'], self.s1.id)

        # 3. KPI status links preserve view_mode, due_head, and session_id
        partial_href = re.search(r'href="([^"]*status=PARTIAL[^"]*)"', cmb_html)
        self.assertIsNotNone(partial_href)
        self.assertIn('view_mode=COMBINED', partial_href.group(1))
        self.assertIn('due_head=ALL', partial_href.group(1))
        self.assertIn(f'session_id={self.acad.id}', partial_href.group(1))

        # 4. Exports under BOTH COMBINED and INDIVIDUAL view modes
        cmb_xlsx = self.client.get(reverse('fees_dues') + f'?session_id={self.acad.id}&view_mode=COMBINED&due_head=ALL&export=excel')
        self.assertTrue(cmb_xlsx.content.startswith(b'PK'))
        wb_cmb = load_workbook(io.BytesIO(cmb_xlsx.content))
        self.assertIn('Student-Wise Dues', wb_cmb.sheetnames)
        ws_cmb = wb_cmb['Student-Wise Dues']
        self.assertEqual(ws_cmb.cell(row=ws_cmb.max_row, column=12).value, 3600.0)
        self.assertTrue(self.client.get(
            reverse('fees_dues') + f'?session_id={self.acad.id}&view_mode=COMBINED&due_head=ALL&export=pdf'
        ).content.startswith(b'%PDF'))

        ind_xlsx = self.client.get(reverse('fees_dues') + f'?session_id={self.acad.id}&view_mode=INDIVIDUAL&due_head=ALL&export=excel')
        self.assertTrue(ind_xlsx.content.startswith(b'PK'))
        wb_ind = load_workbook(io.BytesIO(ind_xlsx.content))
        self.assertIn('Consolidated Dues', wb_ind.sheetnames)
        self.assertEqual(wb_ind['Consolidated Dues'].cell(row=wb_ind['Consolidated Dues'].max_row, column=12).value, 3600.0)
        self.assertTrue(self.client.get(
            reverse('fees_dues') + f'?session_id={self.acad.id}&view_mode=INDIVIDUAL&due_head=ALL&export=pdf'
        ).content.startswith(b'%PDF'))

        # 5. Graceful update_due_date guard for non-installment IDs (no 404/500)
        for bad_id in ('ex_999', 'prev_999', 'comb_999'):
            guard_res = self.client.post(
                reverse('fees_dues') + f'?session_id={self.acad.id}',
                {'action': 'update_due_date', 'installment_id': bad_id, 'new_due_date': '2026-12-28'},
            )
            self.assertEqual(guard_res.status_code, 302)

        # 6. WhatsApp reminder formatting for Tuition + Extra Add-ons and standalone Extra Charges
        wa_both = build_fee_reminder_whatsapp_message(
            student_name='Aarav Deshmukh',
            student_code=self.s1.student_code,
            roll_number=self.adm1.roll_number,
            standard='11th - CET',
            current_pending_amount=3300,
            previous_dues_pending=0,
            overall_pending_amount=3300,
            next_due_date=today.strftime('%d %B %Y'),
            branch_name='Vaijapur Main',
            session_name=self.acad.display_name,
            tuition_pending_amount=2500,
            extra_pending_amount=800,
            extra_items_summary='Lab Fee - Lab Manual',
        )
        self.assertIn('Tuition Fee', wa_both)
        self.assertIn('Extra Add-ons', wa_both)
        self.assertIn('Lab Manual', wa_both)

        wa_extra_only = build_fee_reminder_whatsapp_message(
            student_name='Meera Joshi',
            student_code=self.s2.student_code,
            roll_number=self.adm2.roll_number,
            standard='11th - CET',
            current_pending_amount=300,
            previous_dues_pending=0,
            overall_pending_amount=300,
            next_due_date=today.strftime('%d %B %Y'),
            session_name=self.acad.display_name,
            tuition_pending_amount=0,
            extra_pending_amount=300,
            extra_items_summary='Books - ID & Locker Card',
        )
        self.assertIn('Extra Charges', wa_extra_only)
        self.assertIn('ID & Locker Card', wa_extra_only)

        # 7. PreviousSessionDue visibility & end-to-end PREVIOUS_DUE settlement
        prev_acad = AcademicSession.objects.create(
            name=f'{today.year - 1}-{str(today.year)[-2:]}',
            display_name=f'{today.year - 1}-{str(today.year)[-2:]}',
            start_date=timezone.make_aware(dt.datetime(today.year - 1, 1, 1)),
            end_date=timezone.make_aware(dt.datetime(today.year - 1, 12, 31, 23, 59)),
            is_current=False,
            isActive=True,
        )
        prev_due = PreviousSessionDue.objects.create(
            student=self.s2,
            original_session=prev_acad,
            current_session=self.acad,
            outstanding_amount=Decimal('1500.00'),
            collected_amount=Decimal('0.00'),
            description='Prior Session Balance',
        )
        dues_with_prev = self.client.get(reverse('fees_dues') + f'?session_id={self.acad.id}&view_mode=INDIVIDUAL&due_head=ALL')
        self.assertEqual(dues_with_prev.context['kpis']['total_pending_amount'], Decimal('5100.00'))
        self.assertIn(f'previous_due_id={prev_due.id}', dues_with_prev.content.decode('utf-8'))

        cmb_with_prev = self.client.get(reverse('fees_dues') + f'?session_id={self.acad.id}&view_mode=COMBINED&due_head=ALL')
        meera_cmb = {r['student_id']: r for r in cmb_with_prev.context['dues']}[self.s2.id]
        self.assertAlmostEqual(meera_cmb['balance_remaining'], 1800.0)
        self.assertAlmostEqual(meera_cmb['prior_part_balance'], 1500.0)
        self.assertAlmostEqual(meera_cmb['extra_part_balance'], 300.0)

        collect_prev_get = self.client.get(
            reverse('fee_collect') + f'?tab=collect&student_id={self.s2.id}&previous_due_id={prev_due.id}'
        )
        self.assertEqual(collect_prev_get.status_code, 200)
        prev_get_html = collect_prev_get.content.decode('utf-8')
        self.assertIn('value="PREVIOUS_DUE"', prev_get_html)
        self.assertIn(f'value="{prev_due.id}"', prev_get_html)

        collect_prev_post = self.client.post(
            reverse('fee_collect'),
            {
                'action': 'collect_payment',
                'student_id': str(self.s2.id),
                'target_type': 'PREVIOUS_DUE',
                'previous_due_id': str(prev_due.id),
                'amount': '1500',
                'payment_mode': 'CASH',
                'payment_date': today.strftime('%Y-%m-%d'),
            },
        )
        self.assertEqual(collect_prev_post.status_code, 302)
        prev_due.refresh_from_db()
        self.assertEqual(prev_due.collected_amount, Decimal('1500.00'))
        self.assertTrue(prev_due.is_cleared)

        # 8. In-place Quick Collect Modal GET & POST settles Aarav's combined Tuition + Extra dues
        modal_get = self.client.get(
            reverse('collect_fee_modal', kwargs={'student_id': self.s1.id}) + f'?admission_id={self.adm1.id}&scope=COMBINED'
        )
        self.assertEqual(modal_get.status_code, 200)
        self.assertIn('3300', modal_get.content.decode('utf-8'))

        modal_post = self.client.post(
            reverse('collect_fee_modal', kwargs={'student_id': self.s1.id}) + f'?admission_id={self.adm1.id}',
            {
                'admission_id': str(self.adm1.id),
                'payment_scope': 'COMBINED',
                'amount': '3300',
                'payment_mode': 'UPI',
                'payment_date': today.strftime('%Y-%m-%d'),
            },
        )
        self.assertEqual(modal_post.status_code, 200)
        self.ch_lab.refresh_from_db()
        self.assertEqual(self.ch_lab.status, 'PAID')

        dues_after = self.client.get(reverse('fees_dues') + f'?session_id={self.acad.id}&view_mode=COMBINED&due_head=ALL')
        self.assertEqual(dues_after.context['kpis']['total_pending_amount'], Decimal('300.00'))
        self.assertEqual(len(dues_after.context['dues']), 1)
        self.assertEqual(dues_after.context['dues'][0]['student_id'], self.s2.id)
