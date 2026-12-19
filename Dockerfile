FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY proxy_server.py .
COPY proxy_upgrades.py .
COPY index.html .
EXPOSE 8000
CMD ["uvicorn", "proxy_server:app", "--host", "0.0.0.0", "--port", "8000"]
