FROM python:3.12-alpine
RUN pip install --no-cache-dir aiohttp==3.10.* cryptography \
 && mkdir /data && chown 1000:1000 /data
COPY server/app.py /app/app.py
USER 1000:1000
ENV BLEBOO_DATA=/data
EXPOSE 8103
CMD ["python3", "-u", "/app/app.py"]
