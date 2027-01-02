#!/bin/sh
set -eu
cd /app/src
echo "Starting database migrations..."
python manage.py migrate --noinput
case "$(printf '%s' "${RUBRIC_DEMO_MODE:-false}" | tr '[:upper:]' '[:lower:]')" in
  1|true|yes|on)
    echo "Checking demo data state..."
    python manage.py reset_demo --if-stale
    echo "Starting gunicorn (demo mode, access log to stdout)..."
    exec gunicorn rubric.wsgi:application --bind 0.0.0.0:8080 --workers 3 --access-logfile -
    ;;
  *)
    echo "Seeding initial fixture data if database is empty..."
    python manage.py seed_fixtures --on-boot
    echo "Starting gunicorn..."
    exec gunicorn rubric.wsgi:application --bind 0.0.0.0:8080 --workers 3
    ;;
esac
