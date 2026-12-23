FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY *.py ./
# Keep handled-transaction state and carts across restarts: mount a volume at /data.
ENV STATE_FILE=/data/bot_state.json
ENV CARTS_FILE=/data/carts.json
RUN mkdir -p /data
CMD ["python", "bot.py"]
