"""
Django settings for rubric project.
"""

import os
import sys
from pathlib import Path
import dj_database_url
from django.core.exceptions import ImproperlyConfigured
from dotenv import load_dotenv

# Build paths inside the project like this: BASE_DIR / 'subdir'.
BASE_DIR = Path(__file__).resolve().parent.parent

# Ensure src/ is on Python module search path
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

# Load environment variables from src/.env if present
load_dotenv(BASE_DIR / '.env')

_DEV_SECRET_KEYS = {
    'dev-only-not-for-production',
    'dev-only-not-for-production-w8mv4t1tgl&yfgyhndd*95ku*@#vf4)3wa2tzaogxfnuxklzne',
    'build-only-secret',
}

RUBRIC_PRODUCTION = os.environ.get('RUBRIC_PRODUCTION', 'false').strip().lower() in ('1', 'true', 'yes', 'on')
RUBRIC_DEMO_MODE = os.environ.get('RUBRIC_DEMO_MODE', 'false').strip().lower() in ('1', 'true', 'yes', 'on')
RUBRIC_CLIENT_IP_HEADER = os.environ.get('RUBRIC_CLIENT_IP_HEADER', '').strip()

_env_secret_key = os.environ.get('DJANGO_SECRET_KEY', '').strip()
if RUBRIC_PRODUCTION:
    if not _env_secret_key or _env_secret_key in _DEV_SECRET_KEYS:
        raise ImproperlyConfigured(
            'DJANGO_SECRET_KEY must be set to a unique non-dev value when RUBRIC_PRODUCTION=true.'
        )
    SECRET_KEY = _env_secret_key
    DEBUG = False
    RUBRIC_SEED_DEMO_LOGINS = False
    RUBRIC_COOKIE_SECURE = True
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')
else:
    # Quick-start development settings - unsuitable for production
    SECRET_KEY = (
        _env_secret_key
        or 'dev-only-not-for-production-w8mv4t1tgl&yfgyhndd*95ku*@#vf4)3wa2tzaogxfnuxklzne'
    )
    DEBUG = os.environ.get('DJANGO_DEBUG', 'true').lower() in ('true', '1', 'yes')
    RUBRIC_SEED_DEMO_LOGINS = os.environ.get('RUBRIC_SEED_DEMO_LOGINS', 'false').strip().lower() in ('1', 'true', 'yes', 'on')
    # Session cookie security setting: defaults to False for localhost docker compose adoptability,
    # set to True in production environments behind TLS (DECISIONS.md #14).
    RUBRIC_COOKIE_SECURE = os.environ.get('RUBRIC_COOKIE_SECURE', 'false').lower() in ('true', '1', 'yes')
    SESSION_COOKIE_SECURE = RUBRIC_COOKIE_SECURE
    CSRF_COOKIE_SECURE = RUBRIC_COOKIE_SECURE

hosts_str = os.environ.get('DJANGO_ALLOWED_HOSTS', '*')
if hosts_str == '*':
    ALLOWED_HOSTS = ['*']
else:
    ALLOWED_HOSTS = [h.strip() for h in hosts_str.split(',') if h.strip()]

# Application definition
# Note: django.contrib.admin is intentionally removed (P-08: never shipped)
INSTALLED_APPS = [
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    # Rubric domain apps
    'accounts',
    'events',
    'teams',
    'submissions',
    'judging',
    'voting',
    'api',
    'audit',
    'importer',
]

AUTH_USER_MODEL = 'accounts.User'

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'whitenoise.middleware.WhiteNoiseMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
    # Rubric auth: resolves raw tokens into request.actor
    'accounts.middleware.AuthMiddleware',
]


ROOT_URLCONF = 'rubric.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [BASE_DIR / 'templates'],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
                'rubric.context_processors.navigation',
            ],
        },
    },
]

WSGI_APPLICATION = 'rubric.wsgi.application'

# Database
# Configured via dj-database-url reading DATABASE_URL from environment
DATABASES = {
    'default': dj_database_url.config(
        default=os.environ.get(
            'DATABASE_URL',
            'postgresql://rubric:rubric_dev_only@localhost:5432/rubric_dev',
        ),
        conn_max_age=600,
        conn_health_checks=True,
    )
}

# Password validation
AUTH_PASSWORD_VALIDATORS = [
    {
        'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator',
    },
]

# Internationalization
LANGUAGE_CODE = 'en-us'
TIME_ZONE = 'UTC'
USE_I18N = True
USE_TZ = True

# Static files (CSS, JavaScript, Images)
STATIC_URL = '/static/'
STATICFILES_DIRS = [BASE_DIR / 'static']
STATIC_ROOT = BASE_DIR / 'staticfiles'

# Default primary key field type
DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'
