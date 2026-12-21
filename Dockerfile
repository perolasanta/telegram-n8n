FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY main.py bot.py staff_guard.py command_menus.py reports.py receipt_generator.py whatsapp.py whatsapp_state.py paystack_transfer.py http_clients.py ./
COPY scripts/ ./scripts/

EXPOSE 8001

CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8001"]
