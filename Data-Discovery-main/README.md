# OMES Access Estate Review

OMES inventories Microsoft Access estates, extracts database metadata, classifies modernization candidates, and provides a review portal with tenant-scoped reports.

## Development

Requirements: Python 3.12+, Java 17+, and the Jackcess scanner JARs under `app/java`.

Run the API locally from this directory:

```powershell
python app/main.py
```

The local app listens on `http://127.0.0.1:8080/` and uses local development licensing and report storage. Do not expose development mode to a network.

Run tests with:

```powershell
python -m unittest discover -s tests -v
```

## Hosted Deployment

See [AWS_DEPLOYMENT.md](AWS_DEPLOYMENT.md) for the hosted architecture and [AWS_DEPLOYMENT_RUNBOOK.md](AWS_DEPLOYMENT_RUNBOOK.md) for the EC2 bootstrap, GitHub Actions OIDC setup, and customer-side Windows agent install/update instructions.

Production requires HTTPS, verified email, an explicit estate-root allowlist, S3 report storage with KMS, and a persistent writable data directory. The current SQLite queue/catalog design supports one EC2 instance and one Uvicorn worker; do not scale it horizontally without replacing those coordination layers.

## Data and Secrets

Sample estates, extracted VBA, local scan output, local signing keys, bundled runtimes, and build products are intentionally excluded from Git. Never commit customer databases, reports, credentials, or environment files.