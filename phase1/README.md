# Phase 1 Project - Content Delivery Network (CDN) on Mininet

## File structure
```
cdn_project/
├── topology.py        # Mininet topology + automatic service startup
├── controller.py       # Controller (heartbeat, health tracking, purge, cache stats)
├── origin_server.py    # Origin server
├── edge_server.py      # Edge server (cache + heartbeat)
├── client.py            # Client
├── requirements.txt
├── origin_files/        # Sample files (created automatically)
└── logs/                 # Per-service logs (created automatically)
```

## 1. Installing prerequisites (Ubuntu/Debian)

```bash
sudo apt update
sudo apt install -y python3 python3-pip git

# Install Mininet
sudo apt install -y mininet
# or, if you need to build from source:
# git clone https://github.com/mininet/mininet
# cd mininet && sudo ./util/install.sh -a

# Install Python packages (system-wide, since Mininet runs as root)
sudo pip3 install -r requirements.txt
```

Verify the Mininet installation:
```bash
sudo mn --test pingall
```

## 2. Running the project

From inside the project folder:
```bash
sudo python3 topology.py
```

This builds the topology and automatically starts the controller, the origin
server, and both edge servers. Wait a few seconds for the first heartbeat to
be sent, then from the Mininet CLI:

```
mininet> client python3 /full/path/cdn_project/client.py --file A.txt --controller-host 10.0.0.10
```

(Find the full project path with `pwd`, or use the absolute path used in the scripts.)

## 3. Test scenarios (as required by the assignment)

### Test 1: Basic operation and caching
```
mininet> client python3 .../client.py --file A.txt --controller-host 10.0.0.10
mininet> client python3 .../client.py --file A.txt --controller-host 10.0.0.10
```
On the first request, the edge log should show "CACHE MISS" and "fetching from
origin". On the second request, it should show "CACHE HIT".
You can follow the logs from another terminal:
```bash
tail -f logs/edge1.log logs/edge2.log logs/controller.log
```

### Test 2: Fault tolerance (failover)
```
mininet> link edge1 s1 down
```
Wait a few seconds (more than the HEALTH_TIMEOUT value in controller.py, 6s by
default), then logs/controller.log should show "marked as DOWN".
A new client request should now only be routed to edge2.
To bring it back:
```
mininet> link edge1 s1 up
```

### Test 3: Purge management API
```
mininet> client python3 .../client.py --file B.txt --controller-host 10.0.0.10
mininet> controller curl -X POST http://10.0.0.10:9001/purge -H "Content-Type: application/json" -d '{"file": "B.txt"}'
mininet> client python3 .../client.py --file B.txt --controller-host 10.0.0.10
```
After the purge, the second request for B.txt should again produce a "CACHE MISS".

View cache stats:
```
mininet> controller curl http://10.0.0.10:9001/cache
```

### Test 4: Concurrency and traffic
Two clients (or the same client fired twice back-to-back without waiting), run in parallel:
```
mininet> client python3 .../client.py --file A.txt --controller-host 10.0.0.10 &
mininet> client python3 .../client.py --file B.txt --controller-host 10.0.0.10 &
```
Both edge_server.py and controller.py run with `threaded=True`, so they
should handle both requests concurrently without crashing.

## 4. Stopping the project
Inside the Mininet CLI:
```
mininet> exit
```
Then, if any processes are still running:
```bash
sudo mn -c
sudo pkill -f controller.py
sudo pkill -f edge_server.py
sudo pkill -f origin_server.py
```

## Notes for the final report
- Heartbeat format: a JSON packet over UDP containing the edge's name, host,
  port, cache size, and a timestamp (see `heartbeat_loop` in edge_server.py).
- Edge selection method: the client fetches the list of healthy edges from
  the controller (`GET /edges`) and picks one at random (`random.choice` in
  client.py).
- Cache management: an in-memory dictionary protected by a `threading.Lock`
  inside the `Cache` class; hit/miss counters are tracked and exposed to the
  controller via `/stats`.
