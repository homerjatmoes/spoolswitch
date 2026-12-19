FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 DATA_DIR=/data
WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app
EXPOSE 8099
HEALTHCHECK --interval=60s --timeout=5s CMD python -c "import os,urllib.request as u;u.urlopen('http://127.0.0.1:%s/health'%os.environ.get('WEB_PORT','8099'),timeout=4)"
CMD ["python", "-m", "app.main"]
