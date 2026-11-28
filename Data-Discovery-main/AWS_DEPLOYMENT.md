# OMES Hosted Deployment

Deployments to the single EC2 instance are automated by [`.github/workflows/deploy-ec2.yml`](.github/workflows/deploy-ec2.yml) after the one-time GitHub OIDC/AWS setup. For the contributor handoff, IAM policies, bootstrap, and verification steps, see [AWS_DEPLOYMENT_RUNBOOK.md](AWS_DEPLOYMENT_RUNBOOK.md).

## Architecture

For hosted customer-owned Windows shares, install the customer-side Access agent described in [AWS_DEPLOYMENT_RUNBOOK.md](AWS_DEPLOYMENT_RUNBOOK.md). It scans configured `.mdb`/`.accdb` roots locally and sends sanitized metadata over outbound HTTPS; source files remain in the customer network. Production agent mode disables the legacy EC2 path scanner. With the current account model, create one shared OMES login per customer company; catalogs, agent credentials/jobs, and report prefixes are scoped to that account ID. Do not create separate employee accounts expecting shared company data. SSO and per-employee attribution are not implemented, so this is not a fit where those are procurement requirements.

Do not distribute `omes.exe` when keeping the scanner implementation private. The portable app is for local development/evaluation and its local trial database can be modified by a computer owner. If customers cannot connect their file shares to EC2, the product needs a separately designed signed local agent that calls the hosted licensing service.

## EC2 Setup

1. Use one EC2 instance with persistent EBS storage for the SQLite account database and tenant catalogs. Back it up. This implementation is not configured for multiple application instances or a shared database.
2. Install a supported Python runtime, Java runtime, OMES server files, and the two Java libraries already used by the scanner. Install the server dependencies, including `fastapi`, `uvicorn`, and `boto3`.
3. Create a private S3 bucket with Block Public Access enabled. Configure default SSE-KMS encryption and versioning. Set `OMES_REPORT_KMS_KEY_ARN` and attach an EC2 instance role scoped to the report prefix with `s3:ListBucket`, `s3:GetObject`, `s3:PutObject`, and the required KMS encrypt/decrypt/data-key permissions. Do not configure access keys in the app or client.
4. Store secrets in AWS Secrets Manager or Parameter Store and load them into the service environment. Do not commit them to the repository or place them in a distributable package.
5. Put Nginx or an AWS load balancer in front of Uvicorn for HTTPS. Permit inbound web traffic only through that front end, and restrict SSH/admin access separately.

Example service environment (replace paths and identifiers):

```text
OMES_ENV=production
OMES_DATA_DIR=/var/lib/omes
OMES_SESSION_SECRET=<random secret, at least 32 characters>
OMES_PUBLIC_URL=https://omes.example.com
OMES_EMAIL_FROM=OMES <no-reply@omes.example.com>
AWS_REGION=us-east-1
OMES_AGENT_ONLY=true
OMES_JAVA_DIR=/opt/omes/app/java
OMES_FRONTEND_DIST=/opt/omes/app/frontend/dist
OMES_REPORT_BACKEND=s3
OMES_REPORT_BUCKET=private-omes-reports
OMES_REPORT_PREFIX=omes-reports
OMES_REPORT_KMS_KEY_ARN=arn:aws:kms:region:account:key/key-id
OMES_CORS_ORIGINS=https://omes.example.com
```

The systemd service runs one application worker from the current immutable release behind the local Nginx HTTPS proxy:

```sh
/opt/omes/current/.venv/bin/uvicorn review.api:app --host 127.0.0.1 --port 8080 \
	--workers 1 --proxy-headers --forwarded-allow-ips=127.0.0.1
```

For same-host Nginx, forward `Host`, `X-Forwarded-For`, and `X-Forwarded-Proto`, and keep Uvicorn bound to loopback. If using an ALB directly, bind Uvicorn to the instance interface, set `--proxy-headers --forwarded-allow-ips=*`, and restrict the instance security group so only the ALB can connect to port 8080. The wildcard trust is only appropriate with that network restriction. Production cookies are marked `Secure` and HSTS is sent regardless of the app-side HTTP scheme.

For a multi-customer hosted service, set `OMES_AGENT_ONLY=true`. This disables browser-submitted EC2 paths and allows the website to dispatch scans only to a registered customer agent. Do not mount multiple customers' shares into one shared EC2 instance or populate a global allowlist with customer roots. The direct path scanner is for local development or a single isolated pilot only.

Configure the load balancer target health check to `GET /api/health/ready`; `/api/health` is liveness only. Discovery requests are stored in SQLite and recovered after a process restart. Run one Uvicorn worker on this single-instance deployment; multi-instance deployments need a shared transactional database/queue and coordinated tenant storage.

Verify the `OMES_EMAIL_FROM` address or its domain in Amazon SES in the configured AWS region, request SES production access so messages can reach unverified recipients, and grant the EC2 role permission to send email with SES. Production signup sends a one-hour, single-use verification link; the token is placed in the URL fragment and is not included in the HTTP request to the server. Local development signup remains immediate.

On the first production startup after the verification migration is introduced, all accounts already in the licensing database are marked unverified and must use the resend-verification flow. Schedule this cutover and notify existing users before deploying; the migration runs only once and new production signups already require verification.

## Enterprise Contracts

OMES does not use a payment processor. Sell through your existing enterprise contract and invoice process, then grant or revoke product access on the EC2 host. Run the command as the restricted OMES service account with the same production environment and licensing database used by Uvicorn; do not expose entitlement changes as a public HTTP endpoint.

```sh
sudo -u omes bash -lc 'set -a; . /etc/omes/omes.env; set +a; cd /opt/omes/current/app; /opt/omes/current/.venv/bin/python -m cli.omes license grant --email customer@example.com --actor operator@example.com --reason "Contract ACME-42" --expires-at 2027-01-01T00:00:00Z'
sudo -u omes bash -lc 'set -a; . /etc/omes/omes.env; set +a; cd /opt/omes/current/app; /opt/omes/current/.venv/bin/python -m cli.omes license revoke --email customer@example.com --actor operator@example.com --reason "Contract ACME-42 ended"'
```

Omit `--expires-at` for an entitlement without a scheduled expiry. Every change records the operator, reason, action, expiry, and timestamp in the licensing database. Protect that database and its backups as production records. Access changes only after the account has verified its email address.

Revoking or expiring a contract invalidates existing sessions and blocks sign-in, scans, and report access. A later grant reactivates the account but users must sign in again.

## Local Development

Run `python app/main.py` from this folder. The app binds to loopback, uses local SQLite/file storage, and provides a simulated 24-hour/two-database trial. It exercises signup, scan quotas, saved reports, and account screens, but it is not an anti-tamper production license server.
