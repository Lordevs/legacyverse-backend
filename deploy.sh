#!/bin/bash

# LegacyVerse Backend Deployment Script

echo "Starting LegacyVerse Backend Deployment..."

# Navigate to project directory
cd /var/legacyverse-backend

# Pull latest changes (if using git)
# git pull origin main

# Sync dependencies using uv
UV_CMD="uv"
if ! command -v uv &> /dev/null; then
    if [ -f "/root/.local/bin/uv" ]; then
        UV_CMD="/root/.local/bin/uv"
    else
        echo "Error: uv is not installed!"
        exit 1
    fi
fi

echo "Syncing dependencies with uv..."
$UV_CMD sync

# Run database migrations
echo "Running database migrations..."
$UV_CMD run python manage.py migrate

# Collect static files
echo "Collecting static files..."
$UV_CMD run python manage.py collectstatic --noinput

# Elasticsearch (optional): used only when ELASTICSEARCH_URL is set in .env.
# A local URL means we run it from docker-compose.yml; a remote/hosted URL is left alone.
ES_URL=$($UV_CMD run python manage.py shell -c "from django.conf import settings; print(settings.ELASTICSEARCH_URL)" 2>/dev/null | tail -n 1)
if [ -n "$ES_URL" ]; then
    echo "Elasticsearch configured; preparing search..."
    case "$ES_URL" in
        *localhost*|*127.0.0.1*)
            if command -v docker &> /dev/null; then
                docker compose up -d elasticsearch
                echo "Waiting for Elasticsearch to be healthy..."
                for i in $(seq 1 30); do
                    if curl -fs "$ES_URL/_cluster/health" > /dev/null; then break; fi
                    sleep 2
                done
            else
                echo "Warning: docker not found; expecting Elasticsearch to already run at $ES_URL"
            fi
            ;;
    esac
    # --keep updates documents in place so search is never empty during a deploy.
    # Not fatal: search falls back to the database if Elasticsearch is unreachable.
    $UV_CMD run python manage.py search_reindex --keep || echo "Warning: search_reindex failed; continuing."
else
    echo "ELASTICSEARCH_URL not set; search uses the database."
fi

# Restart services
echo "Restarting services..."
sudo systemctl restart legacyverse.service
sudo systemctl restart legacyverse-mcp.service
sudo systemctl restart nginx

# Check service status
echo "Checking service status..."
sudo systemctl status legacyverse.service --no-pager
sudo systemctl status legacyverse-mcp.service --no-pager
sudo systemctl status nginx --no-pager

echo "Deployment completed!"
echo "Application is available at: http://localhost"
echo "Admin panel: http://localhost/admin/"
echo "API endpoints: http://localhost/api/"
