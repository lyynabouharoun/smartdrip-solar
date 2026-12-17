import time
import paho.mqtt.client as mqtt

c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="tls-test")
c.username_pw_set("dashboard", "DashPass123")
c.tls_set(ca_certs="docker/mosquitto/certs/ca.crt")
c.on_message = lambda cl, u, m: print(m.topic, m.payload.decode())
c.connect("localhost", 8883)
c.subscribe("smartdrip/#", qos=1)
c.loop_start()
time.sleep(30)
c.loop_stop()