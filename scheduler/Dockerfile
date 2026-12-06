FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    ORION_DATA_DIR=/data

WORKDIR /app

# Copy requirements first so Docker caches the install layer
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# Bundle CSS/JS so WhiteNoise serves them with DEBUG off. The throwaway key keeps a
# real secret.key from being baked into the image.
RUN ORION_SECRET_KEY=build-only ORION_DATA_DIR=/tmp/build python manage.py collectstatic --noinput

# Run as a normal user. /data holds the database and secret key: mount a volume there.
# The code is made readable whatever permissions it had where it was copied from
# (a Windows checkout or a zip can arrive owner-only).
RUN useradd --create-home --uid 1000 orion && mkdir -p /data && chown orion:orion /data \
    && chmod -R a+rX /app
USER orion
VOLUME /data

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz')" || exit 1

# daphne serves HTTP and the live-update WebSockets (runserver is for development only).
# ORION_SEED_DEMO=1 loads the Harbor & Pine Studio demo agency on first start (skipped once it exists).
CMD ["sh", "-c", "python manage.py migrate --noinput && if [ \"$ORION_SEED_DEMO\" = 1 ]; then python manage.py seed_demo_agency; fi && exec daphne -b 0.0.0.0 -p 8000 --proxy-headers config.asgi:application"]
