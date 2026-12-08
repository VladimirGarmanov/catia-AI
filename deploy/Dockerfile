FROM python:3.12-slim
WORKDIR /app
COPY requirements-coordinator.txt .
RUN pip install --no-cache-dir -r requirements-coordinator.txt
COPY farm/ farm/
CMD ["python","-m","uvicorn","farm.api:app","--host","0.0.0.0","--port","8000"]
