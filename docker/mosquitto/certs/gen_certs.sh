#!/bin/sh
set -e
DAYS=825

# 1. Certificate authority (CA)
openssl req -x509 -new -nodes -newkey rsa:2048 -sha256 -days $DAYS \
  -keyout ca.key -out ca.crt -subj "/CN=SmartDrip-Solar CA"

# 2. Server key + certificate request
openssl req -new -nodes -newkey rsa:2048 \
  -keyout server.key -out server.csr -subj "/CN=mosquitto"

# 3. Names the clients may use to reach the broker
cat > server.ext <<EXT
subjectAltName = DNS:mosquitto, DNS:localhost, DNS:host.wokwi.internal, IP:127.0.0.1
extendedKeyUsage = serverAuth
EXT

# 4. Sign the server certificate with the CA
openssl x509 -req -in server.csr -CA ca.crt -CAkey ca.key -CAcreateserial \
  -out server.crt -days $DAYS -sha256 -extfile server.ext

rm -f server.csr server.ext ca.srl
chmod 644 ca.crt server.crt server.key
echo "Done: ca.crt ca.key server.crt server.key"