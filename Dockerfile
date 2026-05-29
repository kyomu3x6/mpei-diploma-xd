FROM python:3.11-slim

# Don't write .pyc files and ensure stdout/stderr are unbuffered
# Set timezone to Moscow for correct datetime handling
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=Europe/Moscow

WORKDIR /app

# Install build tools and tzdata for timezone support, then clean up
RUN apt-get update \
    && apt-get install -y --no-install-recommends build-essential tzdata \
    && ln -snf /usr/share/zoneinfo/$TZ /etc/localtime && echo $TZ > /etc/timezone \
    && rm -rf /var/lib/apt/lists/*

# Install Python dependencies first for better layer caching
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# Copy the project files
COPY . .

# Webhook mode listens on 8080 (see bot_main.py)
# EXPOSE 8080

# Default command runs the bot entry point; switches to webhook mode if configured
CMD ["python", "bot_main.py"]


