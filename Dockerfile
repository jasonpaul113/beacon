FROM python:3.12-slim
WORKDIR /app
COPY server.py .
ENV PORT=5023 \
    DB_PATH=/data/tracker.db
VOLUME /data
EXPOSE 5023
CMD ["python", "-u", "server.py"]