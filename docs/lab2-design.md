# Bazar Book Store - Lab 2

## Team Responsibilities

### Fatima
- Frontend service
- Round robin load balancing
- In-memory cache
- Cache invalidation endpoint
- Cache performance testing

### Jana
- Catalog replication
- Order replication
- Independent replica databases
- Synchronous primary-backup replication
- Server-push cache invalidation
- Concurrency protection
- Idempotent purchases and manual recovery
- Docker Compose and integration testing

## System Architecture

The system contains five running service instances:
one Frontend, two Catalog replicas and two Order replicas.

```mermaid
flowchart TD
    Client --> Frontend
    Frontend --> C1[Catalog 1 - Primary]
    Frontend --> C2[Catalog 2 - Backup]
    Frontend --> O1[Order 1 - Primary]
    Frontend --> O2[Order 2 - Backup]
    C2 -->|Forward writes| C1
    C1 -->|Replication| C2
    O2 -->|Forward purchases| O1
    O1 -->|Replication| O2
    O1 -->|Stock update| C1
    C1 -->|Cache invalidation| Frontend
    C1 --> CDB1[(Catalog DB 1)]
    C2 --> CDB2[(Catalog DB 2)]
    O1 --> ODB1[(Order DB 1)]
    O2 --> ODB2[(Order DB 2)]
```

## Services and Ports

| Service | Host Port | Role | Docker Volume |
|---|---|---|---|
| Frontend | 5000 | Gateway and Cache | None |
| Catalog 1 | 5001 | Primary | catalog_data_1 |
| Catalog 2 | 5003 | Backup | catalog_data_2 |
| Order 1 | 5002 | Primary | order_data_1 |
| Order 2 | 5004 | Backup | order_data_2 |

Each backend replica has its own persistent SQLite database.
Services communicate over the bazar-network Docker network.

## Load Balancing

Frontend uses round robin to distribute Catalog and Order
requests between their configured service addresses.

Writes received by backup replicas are forwarded to
their corresponding primary replicas.

This design distributes incoming requests but maintains
a single primary writer for each replicated service.

## Catalog Replication

Catalog uses synchronous primary-backup replication.

1. Receive and validate an update request.
2. Serialize writes at the primary.
3. Invalidate and temporarily block the affected cache entry.
4. Apply the database update and record its replication version.
5. Replicate the updated book values to the backup replica.
6. Complete cache invalidation and replication processing.
7. Return success after successful synchronization.

If the initial cache invalidation fails, no database update
is performed.

Pending replication state is persisted in SQLite.
Version checks protect reads against inconsistent replica state.

## Cache Consistency

The Frontend stores book information in an in-memory cache.

Catalog sends server-push invalidation requests before writes.

The begin phase removes cached information and blocks
reads for the affected book while the update is pending.

The end phase releases the blocked cache entry after
replication has progressed successfully.

Cache generation checks prevent outdated responses from
being reinserted into the cache after invalidation.

Requests encountering pending updates may return HTTP 503.

## Order Replication

Order purchases are coordinated by the primary Order replica.

1. Receive a purchase request with an idempotency key.
2. Check whether the request has already been processed.
3. Check backup availability before a new stock update.
4. Request the Catalog to decrement stock.
5. Store the order and pending replication state.
6. Replicate the order to the backup with the same order ID.
7. Return HTTP 200 after successful replication.

Both Order replicas maintain independent databases.

## Idempotency

Purchase requests support the Idempotency-Key HTTP header.

Repeated requests with the same key and book ID return
the recorded result without creating duplicate orders
or decrementing stock again.

Catalog also records operation identifiers to support
safe recovery of interrupted purchases.

Clients should reuse the original request key when
retrying a purchase with an uncertain outcome.

## Consistency and Concurrency

The design uses:
- Primary-based write serialization.
- SQLite transactions.
- Synchronous replication.
- Replica version and state verification.
- Cache invalidation and generation checks.
- Persistent pending-operation records.

The system may reject reads or writes during failures
instead of returning potentially inconsistent information.

The implemented mechanisms support consistency in the
tested scenarios, but are not a formal proof of linearizability.

## Failure and Recovery

Pending Catalog replication can be recovered using:

    curl -X POST http://localhost:5001/internal/recover/1

A pending purchase can be recovered using its request ID:

    curl -X POST http://localhost:5002/internal/recover-order/REQUEST_ID

Unavailable replicas should be restarted before recovery.

An HTTP 503 response does not necessarily mean that no
database changes occurred. Pending operations must be
recovered or retried using their original identifiers.

## Running the System

Build and start all services:

    sudo docker compose up -d --build

Check service status:

    sudo docker compose ps

Stop services while preserving database volumes:

    sudo docker compose down

## API Examples

Search:

    curl http://localhost:5000/search/Distributed%20Systems

Book information:

    curl http://localhost:5000/info/1

Purchase:

    curl -X POST http://localhost:5000/purchase/1 \
      -H "Idempotency-Key: example-purchase-1"

Cache statistics:

    curl http://localhost:5000/cache/stats

Compare Order replicas:

    curl http://localhost:5002/orders
    curl http://localhost:5004/orders

## Testing Results

The following scenarios were tested successfully:

- Catalog price and quantity replication.
- Concurrent Catalog writes.
- Cache invalidation.
- Catalog replica failure and recovery.
- Order replication.
- Duplicate purchase prevention.
- Concurrent purchases.
- Order replica failure and recovery.
- Pending purchase recovery.
- Round robin request distribution.
- Cache invalidation failure.
- Concurrent reads and writes.

Detailed experimental results are available in
[output.txt](output.txt).

## Web Application Integration

The React web application runs on port 5173 using Vite.
Its API proxy forwards requests to Frontend on port 5000.

Each purchased copy receives a unique idempotency key.
Pending purchase identifiers are retained in sessionStorage
for safe retries within the same browser tab session.

The backend handles stock validation, replication and recovery.
The browser application runs separately from Docker Compose.

Web integration test results are recorded in output.txt.

## Known Limitations

- Fixed primary replicas without automatic failover.
- Manual recovery of pending operations.
- No distributed ACID transaction across Catalog and Order.
- Stock may be updated while a purchase is pending.
- One Frontend instance with a volatile in-memory cache.
- No authentication for public or internal API endpoints.
- Consistency is validated by the tested scenarios rather
  than formally guaranteed under arbitrary failures.
