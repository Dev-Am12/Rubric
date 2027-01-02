"""Tests for safe deployment defaults: RUBRIC_PRODUCTION, secret validation, CSRF behind proxy, and client IP helper."""

import importlib
import os
import sys
from datetime import timedelta
from unittest.mock import patch

from django.core.exceptions import ImproperlyConfigured
from django.test import Client, RequestFactory, TestCase, override_settings
from django.utils import timezone

from accounts.models import AuthAttempt, User
from events.models import Event, VotingAccess
from services import accounts as accounts_service
from voting import views as voting_views


def _reload_settings_with_env(env_overrides):
    """Reload rubric.settings under a patched environment (without touching src/.env values)."""
    clean_env = {
        k: v for k, v in os.environ.items()
        if k not in {
            'RUBRIC_PRODUCTION',
            'DJANGO_SECRET_KEY',
            'DJANGO_DEBUG',
            'RUBRIC_SEED_DEMO_LOGINS',
            'RUBRIC_COOKIE_SECURE',
            'RUBRIC_CLIENT_IP_HEADER',
        }
    }
    clean_env.update(env_overrides)
    orig_module = sys.modules.get('rubric.settings')
    try:
        with patch.dict(os.environ, clean_env, clear=True), patch('dotenv.load_dotenv'):
            sys.modules.pop('rubric.settings', None)
            return importlib.import_module('rubric.settings')
    finally:
        if orig_module is not None:
            sys.modules['rubric.settings'] = orig_module
        else:
            sys.modules.pop('rubric.settings', None)


class ProductionSettingsTests(TestCase):
    def test_production_mode_refuses_unset_secret(self):
        with self.assertRaises(ImproperlyConfigured):
            _reload_settings_with_env({'RUBRIC_PRODUCTION': 'true'})

    def test_production_mode_refuses_dev_secret_short(self):
        with self.assertRaises(ImproperlyConfigured):
            _reload_settings_with_env({
                'RUBRIC_PRODUCTION': 'true',
                'DJANGO_SECRET_KEY': 'dev-only-not-for-production',
            })

    def test_production_mode_refuses_dev_secret_full(self):
        with self.assertRaises(ImproperlyConfigured):
            _reload_settings_with_env({
                'RUBRIC_PRODUCTION': 'true',
                'DJANGO_SECRET_KEY': 'dev-only-not-for-production-w8mv4t1tgl&yfgyhndd*95ku*@#vf4)3wa2tzaogxfnuxklzne',
            })

    def test_production_mode_refuses_build_only_secret(self):
        with self.assertRaises(ImproperlyConfigured):
            _reload_settings_with_env({
                'RUBRIC_PRODUCTION': 'true',
                'DJANGO_SECRET_KEY': 'build-only-secret',
            })

    def test_production_mode_enforces_hardened_settings(self):
        mod = _reload_settings_with_env({
            'RUBRIC_PRODUCTION': 'true',
            'DJANGO_SECRET_KEY': 'a-unique-production-secret-key-for-testing-only-123456',
            'DJANGO_DEBUG': 'true',
            'RUBRIC_SEED_DEMO_LOGINS': 'true',
            'RUBRIC_COOKIE_SECURE': 'false',
        })
        self.assertTrue(mod.RUBRIC_PRODUCTION)
        self.assertFalse(mod.DEBUG)
        self.assertFalse(mod.RUBRIC_SEED_DEMO_LOGINS)
        self.assertTrue(mod.RUBRIC_COOKIE_SECURE)
        self.assertTrue(mod.SESSION_COOKIE_SECURE)
        self.assertTrue(mod.CSRF_COOKIE_SECURE)
        self.assertEqual(mod.SECURE_PROXY_SSL_HEADER, ('HTTP_X_FORWARDED_PROTO', 'https'))

    def test_defaults_outside_production(self):
        mod = _reload_settings_with_env({})
        self.assertFalse(mod.RUBRIC_PRODUCTION)
        self.assertFalse(mod.RUBRIC_SEED_DEMO_LOGINS)
        self.assertFalse(mod.RUBRIC_COOKIE_SECURE)
        self.assertFalse(mod.SESSION_COOKIE_SECURE)
        self.assertFalse(mod.CSRF_COOKIE_SECURE)
        self.assertEqual(mod.RUBRIC_CLIENT_IP_HEADER, '')
        self.assertTrue(mod.DATABASES['default'].get('CONN_HEALTH_CHECKS'))


class ProductionProxyCsrfTests(TestCase):
    def setUp(self):
        self.event = Event.objects.create(
            slug='prod-csrf-event',
            name='Prod CSRF Event',
            submissions_close_at=timezone.now() + timedelta(days=7),
            is_current=True,
        )
        self.user = User.objects.create_user(
            email='produser@example.org',
            password='strong-password-123',
            display_name='Prod User',
        )

    @override_settings(
        RUBRIC_PRODUCTION=True,
        RUBRIC_COOKIE_SECURE=True,
        SESSION_COOKIE_SECURE=True,
        CSRF_COOKIE_SECURE=True,
        SECURE_PROXY_SSL_HEADER=('HTTP_X_FORWARDED_PROTO', 'https'),
    )
    def test_https_origin_login_post_behind_proxy_passes_csrf(self):
        client = Client(enforce_csrf_checks=True)
        get_resp = client.get(
            '/login',
            HTTP_HOST='rubric.example.org',
            HTTP_X_FORWARDED_PROTO='https',
        )
        self.assertEqual(get_resp.status_code, 200)
        csrf_cookie = get_resp.cookies.get('csrftoken')
        self.assertIsNotNone(csrf_cookie)
        self.assertTrue(csrf_cookie['secure'])

        post_resp = client.post(
            '/login',
            {
                'email': 'produser@example.org',
                'password': 'strong-password-123',
                'csrfmiddlewaretoken': csrf_cookie.value,
            },
            HTTP_HOST='rubric.example.org',
            HTTP_ORIGIN='https://rubric.example.org',
            HTTP_X_FORWARDED_PROTO='https',
            HTTP_X_FORWARDED_FOR='203.0.113.10',
        )
        self.assertEqual(post_resp.status_code, 302)
        session_cookie = post_resp.cookies.get('session')
        self.assertIsNotNone(session_cookie)
        self.assertTrue(session_cookie['secure'])


class ClientIpHelperTests(TestCase):
    def setUp(self):
        self.rf = RequestFactory()
        self.event = Event.objects.create(
            slug='client-ip-event',
            name='Client IP Event',
            submissions_close_at=timezone.now() + timedelta(days=7),
            voting_access=VotingAccess.OPEN,
            is_current=True,
        )

    @override_settings(RUBRIC_PRODUCTION=False)
    def test_xff_ignored_outside_production(self):
        req = self.rf.post(
            '/login',
            REMOTE_ADDR='10.0.0.5',
            HTTP_X_FORWARDED_FOR='198.51.100.1, 203.0.113.99',
        )
        self.assertEqual(accounts_service.get_client_ip(req), '10.0.0.5')
        self.assertEqual(voting_views._request_identity(req)['ip'], '10.0.0.5')

        client = Client()
        client.post(
            '/login',
            {'email': 'nobody@example.org', 'password': 'bad'},
            REMOTE_ADDR='10.0.0.5',
            HTTP_X_FORWARDED_FOR='198.51.100.1, 203.0.113.99',
        )
        self.assertTrue(AuthAttempt.objects.filter(ip_hash=accounts_service.hash_ip('10.0.0.5')).exists())
        self.assertFalse(AuthAttempt.objects.filter(ip_hash=accounts_service.hash_ip('203.0.113.99')).exists())

    @override_settings(RUBRIC_PRODUCTION=True)
    def test_last_xff_used_in_production(self):
        req = self.rf.post(
            '/login',
            REMOTE_ADDR='10.0.0.5',
            HTTP_X_FORWARDED_FOR='198.51.100.1, 203.0.113.99',
        )
        self.assertEqual(accounts_service.get_client_ip(req), '203.0.113.99')
        self.assertEqual(voting_views._request_identity(req)['ip'], '203.0.113.99')

        client = Client()
        client.post(
            '/login',
            {'email': 'nobody@example.org', 'password': 'bad'},
            REMOTE_ADDR='10.0.0.5',
            HTTP_X_FORWARDED_FOR='198.51.100.1, 203.0.113.99',
        )
        self.assertTrue(AuthAttempt.objects.filter(ip_hash=accounts_service.hash_ip('203.0.113.99')).exists())
        self.assertFalse(AuthAttempt.objects.filter(ip_hash=accounts_service.hash_ip('10.0.0.5')).exists())

    @override_settings(RUBRIC_PRODUCTION=True)
    def test_production_falls_back_to_remote_addr_without_xff(self):
        req = self.rf.get('/login', REMOTE_ADDR='10.0.0.5')
        self.assertEqual(accounts_service.get_client_ip(req), '10.0.0.5')
