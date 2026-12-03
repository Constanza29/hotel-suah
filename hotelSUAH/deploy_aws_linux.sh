#!/bin/bash
# ========================================================
# DESPLIEGUE AUTOMATIZADO EN AWS EC2 (UBUNTU 24.04 LTS)
# Sistema Unificado de Administracion Hotelera (SUAH)
# ========================================================

set -e

APP_DIR="/var/www/suah_hotel"
REPO_URL="https://github.com/Constanza29/hotel-suah.git"

echo "=== 1. Instalando dependencias de sistema (Python, MySQL client, Nginx, Git) ==="
sudo apt-get update
sudo apt-get install -y python3-pip python3-venv python3-dev build-essential pkg-config libmysqlclient-dev mysql-client nginx git curl

echo "=== 2. Actualizando repositorio en $APP_DIR ==="
sudo mkdir -p $APP_DIR
sudo chown -R $USER:$USER $APP_DIR

if [ ! -d "$APP_DIR/.git" ]; then
    git clone $REPO_URL $APP_DIR
else
    cd $APP_DIR
    git pull origin main
fi

echo "=== 3. Creando entorno virtual e instalando dependencias Python + AWS ==="
if [ ! -d "$APP_DIR/venv" ]; then
    python3 -m venv $APP_DIR/venv
fi
source $APP_DIR/venv/bin/activate
pip install --upgrade pip
pip install -r $APP_DIR/hotelSUAH/requirements.txt
pip install gunicorn mysqlclient

echo "=== 4. Verificando archivo .env ==="
if [ ! -f "$APP_DIR/hotelSUAH/.env" ]; then
    cp $APP_DIR/hotelSUAH/.env.example $APP_DIR/hotelSUAH/.env
    echo ""
    echo ">>> SE CREO $APP_DIR/hotelSUAH/.env <<<"
    echo ">>> Editalo con tus datos de RDS ejecutando: nano $APP_DIR/hotelSUAH/.env"
    echo ">>> Luego vuelve a correr: bash $APP_DIR/hotelSUAH/deploy_aws_linux.sh"
    exit 0
fi

echo "=== 5. Ejecutando migraciones y archivos estaticos ==="
cd $APP_DIR/hotelSUAH
python manage.py migrate --noinput
python manage.py collectstatic --noinput

echo "=== 6. Configurando servicio Systemd (Gunicorn) ==="
sudo tee /etc/systemd/system/suah.service > /dev/null <<EOF
[Unit]
Description=Gunicorn daemon para Hotel SUAH
After=network.target

[Service]
User=$USER
Group=www-data
WorkingDirectory=$APP_DIR/hotelSUAH
EnvironmentFile=$APP_DIR/hotelSUAH/.env
ExecStart=$APP_DIR/venv/bin/gunicorn --workers 3 --bind 127.0.0.1:8000 hotelSUAH.wsgi:application
Restart=always

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable suah
sudo systemctl restart suah

echo "=== 7. Configurando Nginx como Proxy Inverso ==="
sudo cp $APP_DIR/hotelSUAH/nginx_suah.conf /etc/nginx/sites-available/suah
sudo ln -sf /etc/nginx/sites-available/suah /etc/nginx/sites-enabled/suah
sudo rm -f /etc/nginx/sites-enabled/default
sudo nginx -t
sudo systemctl enable nginx
sudo systemctl restart nginx

echo "========================================================"
echo "  SUAH DESPLEGADO CON EXITO EN AWS EC2 + NGINX + GUNICORN"
echo "========================================================"
