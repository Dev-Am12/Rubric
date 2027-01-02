#!/bin/sh
set -eu
cd /app/src
python manage.py migrate --noinput
case "$(printf '%s' "${RUBRIC_DEMO_MODE:-false}" | tr '[:upper:]' '[:lower:]')" in
  1|true|yes|on)
    python manage.py reset_demo --if-stale
    ;;
  *)
    python manage.py seed_fixtures --on-boot
    ;;
esac
exec gunicorn rubric.wsgi:application --bind 0.0.0.0:8080 --workers 3
