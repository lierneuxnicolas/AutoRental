FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

WORKDIR /app

# Les bibliothèques système permettent d’installer le client Python de MySQL.
RUN apt-get update \
    && apt-get install --no-install-recommends -y \
        build-essential \
        pkg-config \
        default-libmysqlclient-dev \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir -r /app/requirements.txt \
    && pip install --no-cache-dir gunicorn

# This build expects Backend as its context.
COPY manage.py /app/manage.py
COPY accounts/ /app/accounts/
COPY common/ /app/common/
COPY config/ /app/config/
COPY inspections/ /app/inspections/
COPY interventions/ /app/interventions/
COPY invoicing/ /app/invoicing/
COPY notifications/ /app/notifications/
COPY payments/ /app/payments/
COPY reservations/ /app/reservations/
COPY vehicles/ /app/vehicles/

EXPOSE 8000

# Gunicorn utilise le port fourni par l’hôte, ou 8000 par défaut.
CMD ["sh", "-c", "gunicorn config.wsgi:application --bind 0.0.0.0:${PORT:-8000} --workers ${GUNICORN_WORKERS:-2} --timeout ${GUNICORN_TIMEOUT:-120}"]