# ==========================================================
# Dockerfile de Producción - Hotel SUAH (Django + Gunicorn)
# ==========================================================
FROM python:3.12-slim

# Evitar archivos .pyc y asegurar logs en tiempo real
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

# Dependencias de sistema para compilar mysqlclient y Pillow
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    pkg-config \
    default-libmysqlclient-dev \
    && rm -rf /var/lib/apt/lists/*

# Instalar dependencias Python (aprovechando caché de capas Docker)
COPY requirements.txt /app/
RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir -r requirements.txt gunicorn mysqlclient

# Copiar código fuente de la aplicación
COPY . /app/

# Recolectar archivos estáticos para producción
RUN python manage.py collectstatic --noinput

EXPOSE 8000

# Arrancar servidor WSGI Gunicorn
CMD ["gunicorn", "--workers", "3", "--bind", "0.0.0.0:8000", "hotelSUAH.wsgi:application"]
