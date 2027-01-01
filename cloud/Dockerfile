# A construire depuis la racine du dépôt : docker build -f cloud/Dockerfile .
FROM python:3.11-slim

WORKDIR /srv

COPY cloud/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY cloud/app.py cloud/app.py
COPY ia/models/model_fog.joblib ia/models/model_fog.joblib

# L'hébergeur donne le port dans $PORT (8080 en local)
CMD ["sh", "-c", "uvicorn cloud.app:app --host 0.0.0.0 --port ${PORT:-8080}"]
