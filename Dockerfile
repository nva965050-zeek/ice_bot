FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY bot.py .
# Mount a Render disk at /data to keep the database across deploys
RUN mkdir -p /data
ENV DB_PATH=/data/hockey.db PYTHONUNBUFFERED=1
CMD ["python", "bot.py"]
