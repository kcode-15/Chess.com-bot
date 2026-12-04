FROM python:3.11-slim

# Install Stockfish directly from Debian repositories
RUN apt-get update && apt-get install -y --no-install-recommends \
    stockfish \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# Render injects the PORT environment variable automatically
EXPOSE 10000

CMD ["python", "bot.py"]
