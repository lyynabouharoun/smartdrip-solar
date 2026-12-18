FROM python:3.11-slim

WORKDIR /app

COPY requirements.txt .

RUN pip install --no-cache-dir -r requirements.txt

# Task 1: decision logic + AI predictor next to the Fog service
COPY fog_service.py decision.py predictor.py ./

CMD ["python", "-u", "fog_service.py"]
