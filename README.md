# CrypSim — Real-time Crypto Trading Simulator

CrypSim is a paper-trading platform that simulates cryptocurrency trading using live market prices and virtual funds. Built with FastAPI, SQLite and a vanilla JavaScript frontend, it focuses on order execution, transactional correctness, real-time updates and backend performance.

**[Live demo](https://cryp-sim.vercel.app/)** · **[AWS EC2 deployment branch](https://github.com/karanw330/CrypSim/tree/EC2)** · **[API source](app/)**

> The demo is configured to use Render's free-tier backend. Cold starts can be slow, and database storage is not guaranteed to persist. This is a simulator, not a real-money exchange.

## Features

- Live cryptocurrency prices from Finnhub, streamed to the frontend over WebSockets.
- Market, limit and stop orders, with order cancellation and modification.
- Per-symbol priority queues for price-triggered limit and stop orders.
- Virtual wallets, reserved funds and assets, portfolio tracking and trade history.
- JWT authentication, refresh tokens and password hashing.
- Real-time trade and balance updates, with active order recovery on backend startup.

## Backend design

```mermaid
flowchart TD
    F["Browser / JavaScript frontend"] -->|REST: orders and account| A["FastAPI"]
    M["Finnhub market feed"] -->|WebSocket| T["Price tick handler"]
    A --> H["Per-symbol limit and stop heaps"]
    T --> H
    H --> S["Transactional trade settlement"]
    A --> D[("SQLite")]
    S --> D
    S -->|After commit| W["WebSocket notifications"]
    T --> W
    W --> F
    D -->|Recover active orders on startup| H
```

CrypSim executes simulated orders against incoming market prices, rather than matching customer orders against one another like an exchange.

### Correctness and security

- Cash balances, reservations and trade totals are stored as integer cents to avoid floating-point errors in cash accounting.
- Server-side market prices are used for execution instead of trusting client-provided prices.
- Order ownership and active status are checked during cancellation and modification.
- A guarded SQL update prevents stale heap entries from settling an order twice.
- Settlement updates the order, trade, wallet and portfolio within a single database transaction.
- Cancel-and-replace operations are atomic: if the replacement fails, the original cancellation is rolled back.
- Startup requires a configured JWT secret; password hashes are not printed in logs.

## Performance

Final benchmark of the matching and settlement path at [ffa5ace](https://github.com/karanw330/CrypSim/commit/ffa5ace57f7d96d9bbe251c9c0d699013bd52290), compared with [de2b204](https://github.com/karanw330/CrypSim/commit/de2b204092fb449180712427e59b703997e5c71e).

| Workload | Storage | Previous orders/sec | Final orders/sec | Change |
| --- | --- | ---: | ---: | ---: |
| 1,000 mixed | tmpfs | 2,206 | 4,683 | +112.3% |
| 10,000 mixed | tmpfs | 3,033 | 4,597 | +51.5% |
| 10,000 mixed + local WebSocket | tmpfs | 3,032 | 4,323 | +42.5% |
| 50,000 mixed | tmpfs | 2,732 | 4,090 | +49.7% |
| 10,000 mixed | ext4 | 465 | 440 | -5.4% |

- **tmpfs:** Memory-backed filesystem, used to measure execution without persistent disk flush latency.
- **ext4:** Disk-backed filesystem, including SQLite's storage commit cost.
- Each result is the median of five runs. The benchmark uses the actual order heaps and SQLite settlement, but excludes HTTP order placement, live network traffic and database seeding.
- The largest improvement came from simplifying the settlement path and removing the redundant active-order query and connection. The individual contribution of each code change was not isolated.
- On ext4, SQLite commits accounted for approximately **82% of the profiled execution time**. The previous and final ext4 run ranges overlap, so the lower median does not establish a regression.
- **26 settlement tests passed** in the final benchmark report, covering reservations, rollback, cancellation, recovery, fractional orders, duplicate protection and the cents migration.

See the [benchmark harness PR](https://github.com/karanw330/CrypSim/pull/44) for the original benchmark approach.

## AWS EC2 & CI/CD

The [`EC2` branch](https://github.com/karanw330/CrypSim/tree/EC2) preserves a separate cloud deployment implementation using **AWS EC2, Jenkins, Docker, Amazon ECR and Kubernetes (Minikube)**.

```mermaid
flowchart LR
    G["GitHub webhook"] --> J["Jenkins on EC2"]
    J --> S["Python syntax check"]
    S --> B["Docker build"]
    B --> E["Amazon ECR"]
    E --> K["Minikube deployment"]
    K --> V["Rollout + health check"]
```

- [Jenkinsfile](https://github.com/karanw330/CrypSim/blob/EC2/Jenkinsfile): checks Python syntax, builds the image, pushes a build-number-tagged image to ECR, refreshes registry credentials and rolls out the deployment.
- [Dockerfile](https://github.com/karanw330/CrypSim/blob/EC2/Dockerfile): packages the FastAPI application with Uvicorn.
- [deployment.yaml](https://github.com/karanw330/CrypSim/blob/EC2/deployment.yaml): configures two replicas, environment secrets, ECR image pull secrets and a readiness probe.
- [service.yaml](https://github.com/karanw330/CrypSim/blob/EC2/service.yaml): exposes the application through a NodePort service; Jenkins verifies the rollout and the `/ping` endpoint.

The EC2 branch is a historical deployment snapshot and does not contain all subsequent master-branch engine and security changes. Its two replicas demonstrate Kubernetes deployment, not a shared-state, horizontally scalable trading engine. The pipeline's port-forward targets one selected pod rather than load-balancing requests across replicas.

See the [EC2 deployment documentation](https://github.com/karanw330/CrypSim/blob/EC2/README.md) for details. The EC2 infrastructure is not assumed to be currently running.

## Technology stack

| Layer | Technology |
| --- | --- |
| Backend | Python, FastAPI, Uvicorn |
| Database | SQLite |
| Market data | Finnhub |
| Real-time communication | WebSockets |
| Authentication | JWT, Argon2 password hashing |
| Frontend | HTML, CSS, vanilla JavaScript |
| Demo hosting | Vercel, Render |
| Deployment experiment (EC2 branch) | Jenkins, Docker, AWS EC2, ECR, Kubernetes |

## Run locally

Use Python 3.11+ (the final benchmark used Python 3.12).

```bash
git clone https://github.com/karanw330/CrypSim.git
cd CrypSim
python -m venv venv
# Linux/macOS: source venv/bin/activate
# Windows: venv\Scripts\activate
pip install -r requirements.txt
```

Create a `.env` file in the repository root:

```env
SECRET_KEY=replace_with_a_strong_random_secret
HASHING_ALGO=HS256
FINNHUB_TOKEN=your_finnhub_api_key
CRYP_SIM_KEY=your_email_app_password
```

The email app password is for OTP email delivery. Never commit real credentials.

Start the backend (the database initializes on startup):

```bash
uvicorn main:app --reload
```

In a separate terminal, from the repository root:

```bash
python -m http.server 3000
```

Open [http://localhost:3000/Frontend/login_page.html](http://localhost:3000/Frontend/login_page.html). API documentation is at [http://127.0.0.1:8000/docs](http://127.0.0.1:8000/docs).

## Future improvements

These are design directions, not implemented features:

- Move complete SQLite transactions to a dedicated worker with a bounded queue to keep blocking database work off the async event loop.
- Benchmark small durable commit batches, writer connection reuse, fewer SQL statements and WAL mode.
- For a broker-scale implementation, separate order intake, market data, execution, durable ledger and notification services; partition execution by symbol and use idempotent event delivery and reconciliation.

The project is a learning-oriented trading simulator, not a production-ready financial system.
