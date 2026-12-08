FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends libgl1 libegl1 libxrender1 libxext6 libsm6 libgomp1 && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements-coordinator.txt requirements-ingest.txt ./
RUN pip install --no-cache-dir -r requirements-ingest.txt
COPY farm farm
ENV MPLBACKEND=Agg
ENTRYPOINT ["python","-m","farm.catalog"]
