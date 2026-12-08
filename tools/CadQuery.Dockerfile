FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends libgl1 libegl1 libxrender1 libxext6 libsm6 libgomp1 && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements-worker.txt .
RUN pip install --no-cache-dir -r requirements-worker.txt
COPY farm farm
ENV PYTHONDONTWRITEBYTECODE=1 HOME=/tmp
