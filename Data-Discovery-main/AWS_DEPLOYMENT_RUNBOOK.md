# AWS EC2 Deployment Runbook

This runbook deploys the current OMES `main` branch to one Ubuntu EC2 instance. It uses Nginx and a Let's Encrypt certificate on the instance rather than an Application Load Balancer to reduce fixed AWS costs. It is a single-instance architecture, not a highly available or multi-instance design. Windows customer servers run a separate signed Access scan agent and make outbound HTTPS connections; they do not expose inbound ports to AWS.

The included GitHub Actions workflow assumes an AWS role using GitHub OIDC, then invokes a root-owned deployment script through Systems Manager (SSM). It stores no AWS access keys in GitHub and opens no inbound SSH port. Production deploys are started manually from the Actions tab after a reviewed change is merged; this avoids relying on paid GitHub environment-review features for a private repository.

## 1. Grant the Contributor Access

1. In GitHub, open `Sandeep123-spec/Data-Discovery` and go to **Settings > Collaborators and teams**.
2. Invite the contributor by their GitHub username. Give **Write** access, not repository administration, unless they specifically need to manage repository settings.
3. Have them enable GitHub two-factor authentication and accept the invitation.
4. Protect `main`: require changes through pull requests and at least one review. Add CI status checks once a workflow exists.
5. GitHub repository access does not grant AWS access. Give the contributor a separate, named AWS identity through IAM Identity Center with only the permissions needed for their role. Do not share the AWS root user or personal credentials.

## 2. Decide the AWS Region and Budget

1. Choose one AWS region for EC2, EBS, S3, KMS, and SES. Keep these services in the same region where practical.
2. Set an AWS Budget and billing alert before creating resources. EC2, EBS, public IPv4, S3, KMS, data transfer, and SES can all incur charges. A free EC2 offer is account-, instance-, and time-limited; verify current AWS pricing for your account and region.
3. Choose a DNS name such as `omes.example.com` and control its DNS records. The domain registration itself may cost money.
4. Size the instance for the Access files and expected scan concurrency. A small instance may be fine for a test estate, but load-test representative files before customer use.

## 3. Create Storage, Encryption, and Email Resources

1. Create a private S3 bucket in the selected region. Enable all S3 Block Public Access settings, bucket versioning, and default SSE-KMS encryption.
2. Create a customer-managed KMS key for the bucket and record its ARN. Limit key administration and usage to the appropriate AWS roles.
3. In Amazon SES, verify the sender email address or its domain in the same region. Request SES production access so verification messages can reach customers outside the SES sandbox.
4. Keep report objects private. The application stores each account's reports below `OMES_REPORT_PREFIX/<user-id>/<job-id>/`.

## 4. Create the EC2 IAM Role

Create an EC2-trusted IAM role and attach it to the instance as an instance profile. It should include:

- `AmazonSSMManagedInstanceCore` so an authorized operator can use Session Manager without opening SSH to the internet.
- A custom S3 policy allowing `s3:ListBucket` on the report bucket, restricted to the configured report prefix, and `s3:GetObject` and `s3:PutObject` only under that prefix.
- KMS permissions needed for S3 SSE-KMS (`kms:Encrypt`, `kms:Decrypt`, `kms:GenerateDataKey`, and `kms:DescribeKey`) scoped to the report key.
- SES `ses:SendEmail` permission scoped to the verified sender identity where supported.

Do not put AWS access keys in the instance environment, GitHub, or the repository. Require IMDSv2 on the EC2 instance.

## Connect GitHub Actions to AWS with OIDC

Create a separate IAM role for GitHub Actions. Do not reuse the EC2 instance role.

1. In IAM, create an OpenID Connect identity provider if one does not already exist:
   - Provider URL: `https://token.actions.githubusercontent.com`
   - Audience: `sts.amazonaws.com`
2. Create an IAM role with a **Web identity** trusted entity for that provider. Restrict its trust policy to the repository and the `production` GitHub Environment. Replace `<account-id>` with the AWS account ID:

```json
{
  "Version": "2012-10-17",
  "Statement": [{
    "Effect": "Allow",
    "Principal": {
      "Federated": "arn:aws:iam::<account-id>:oidc-provider/token.actions.githubusercontent.com"
    },
    "Action": "sts:AssumeRoleWithWebIdentity",
    "Condition": {
      "StringEquals": {
        "token.actions.githubusercontent.com:aud": "sts.amazonaws.com",
        "token.actions.githubusercontent.com:sub": "repo:Sandeep123-spec/Data-Discovery:environment:production"
      }
    }
  }]
}
```

3. Attach this least-privilege permissions policy to the GitHub deployment role. Replace `<region>`, `<account-id>`, and `<instance-id>`:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "SendDeployCommandToOnlyOmesInstance",
      "Effect": "Allow",
      "Action": "ssm:SendCommand",
      "Resource": [
        "arn:aws:ssm:<region>::document/AWS-RunShellScript",
        "arn:aws:ec2:<region>:<account-id>:instance/<instance-id>"
      ]
    },
    {
      "Sid": "PollDeployCommand",
      "Effect": "Allow",
      "Action": "ssm:GetCommandInvocation",
      "Resource": "*"
    }
  ]
}
```

4. In GitHub, open **Settings > Environments**, create an environment named `production`, and restrict deployments to the `main` branch. Add required reviewers if the repository's GitHub plan supports environment protection rules.
5. Add these **Environment variables** to the `production` environment (they are identifiers, not credentials):

| Variable | Value |
| --- | --- |
| `AWS_REGION` | The AWS region containing the EC2 instance |
| `AWS_DEPLOY_ROLE_ARN` | ARN of the GitHub OIDC deployment role |
| `OMES_EC2_INSTANCE_ID` | The single OMES EC2 instance ID, such as `i-0123456789abcdef0` |

6. Confirm the EC2 instance is an SSM managed node with `AmazonSSMManagedInstanceCore` attached, and that `/usr/local/sbin/omes-deploy` is installed as root-owned executable. GitHub's role can invoke that command only on the configured instance.
7. Protect `main` with pull requests and review. The workflow only supports manual dispatch and its job runs only when the selected branch is `main`. The `production` Environment can add another reviewer gate if available on your GitHub plan. The AWS credentials action is pinned to an upstream commit SHA in the workflow.

No repository secrets are required for AWS authentication. GitHub receives short-lived AWS credentials through OIDC. The EC2 instance separately uses a read-only GitHub deploy key to fetch the private source repository.

## 5. Create the Network and EC2 Instance

1. Use a VPC subnet with outbound internet access for OS packages and GitHub. For the simplest one-instance setup, the instance can have a public IP; keep its security group restrictive.
2. Create an EC2 security group with inbound TCP 80 and 443 from the intended client networks, or from the internet if this is a public service. Do not allow inbound ports 22 or 8080. Use Session Manager for administration.
3. Create an Ubuntu LTS x86-64 EC2 instance and attach the IAM role from step 4. Select encrypted EBS volumes and enough persistent capacity for the OS and `/var/lib/omes` data.
4. For production data, attach a separate encrypted EBS volume for `/var/lib/omes`. Format and mount it persistently using its UUID in `/etc/fstab`; verify it mounts after a reboot before proceeding.
5. Assign a stable public address if using a public instance, then create a DNS A record for the chosen hostname. Public IPv4 addresses can incur charges.
6. Confirm Systems Manager reports the instance as online. Open a Session Manager shell from the AWS console or with the AWS CLI under your own named AWS identity.

## 6. Install the Runtime and Create Service Directories

Run the following on the EC2 instance through Session Manager:

```sh
sudo apt-get update
sudo apt-get install -y git openssh-client curl python3.12 python3.12-venv python3-pip \
  openjdk-17-jre-headless nginx certbot python3-certbot-nginx

sudo useradd --system --create-home --home-dir /opt/omes \
  --shell /usr/sbin/nologin omes
sudo install -d -o omes -g omes -m 0750 /opt/omes/releases
sudo install -d -o omes -g omes -m 0750 /var/lib/omes
sudo install -d -o omes -g omes -m 0750 /var/lib/omes/backups
sudo install -d -o omes -g omes -m 0750 /mnt/customer-share
sudo install -d -o root -g omes -m 0750 /etc/omes

python3.12 --version
java -version
```

If the selected Ubuntu LTS does not provide `python3.12` from its configured repositories, use a supported Python 3.12 package source approved by your organization. The tested scanner runtime uses Java 17.

## 7. Allow the EC2 Service Account to Read the Private Repository

Use a repository-specific, read-only GitHub deploy key. Do not use a contributor's personal access token on EC2.

1. Create an SSH key as the `omes` service account:

```sh
sudo -u omes install -d -m 0700 /opt/omes/.ssh
sudo -u omes ssh-keygen -t ed25519 -N '' \
  -C 'omes-ec2-readonly-deploy' -f /opt/omes/.ssh/id_ed25519
sudo chown -R omes:omes /opt/omes/.ssh
sudo chmod 0600 /opt/omes/.ssh/id_ed25519
sudo cat /opt/omes/.ssh/id_ed25519.pub
```

2. In GitHub, open the repository's **Settings > Deploy keys > Add deploy key**. Paste the public key and leave **Allow write access** unchecked.
3. Collect GitHub's SSH host keys, compare the fingerprints with GitHub's currently published SSH host fingerprints, then install the verified file. Do not blindly trust an unverified key scan:

```sh
sudo -u omes ssh-keyscan -t ed25519 github.com > /tmp/github-known-hosts
ssh-keygen -lf /tmp/github-known-hosts
# Verify the fingerprint through GitHub's published SSH host-key documentation first.
sudo install -o omes -g omes -m 0644 /tmp/github-known-hosts /opt/omes/.ssh/known_hosts
rm -f /tmp/github-known-hosts
```

4. Create `/opt/omes/.ssh/config` owned by `omes`, mode `0600`, with:

```text
Host github.com
  HostName github.com
  User git
  IdentityFile /opt/omes/.ssh/id_ed25519
  IdentitiesOnly yes
  StrictHostKeyChecking yes
  UserKnownHostsFile /opt/omes/.ssh/known_hosts
```

## 8. Bootstrap the Deployment Script and Python Environment

After adding the read-only deploy key and verifying GitHub's SSH host keys, clone a temporary bootstrap checkout and install the deployment script as root. The script later fetches exact commit SHAs into immutable release directories. Keep `/var/lib/omes` separate from code releases:

```sh
sudo -u omes git clone --depth 1 --branch main \
  git@github.com:Sandeep123-spec/Data-Discovery.git \
  /opt/omes/bootstrap
sudo install -o root -g root -m 0755 \
  /opt/omes/bootstrap/tools/deploy_ec2.sh /usr/local/sbin/omes-deploy
sudo -u omes python3.12 -m venv /opt/omes/venv
sudo -u omes /opt/omes/venv/bin/pip install --upgrade pip
```

The release `requirements.txt` pins FastAPI, Pydantic, and Uvicorn and bounds Boto3 to the compatible major version. For strict reproducibility, generate and test a complete transitive lock file before a broad production launch. The scanner JARs are included in each source release under `app/java`.

## 9. Configure Production Environment

Generate a new stable session secret and store it in AWS Secrets Manager or another approved secret store. It must remain stable across restarts and be at least 32 characters:

```sh
openssl rand -hex 48
```

Create `/etc/omes/omes.env` as a root-owned file, readable only by root and the service group. Replace every example value:

```text
OMES_ENV=production
OMES_DATA_DIR=/var/lib/omes
OMES_SESSION_SECRET=<generated-secret>
OMES_PUBLIC_URL=https://omes.example.com
OMES_EMAIL_FROM="OMES <no-reply@omes.example.com>"
AWS_REGION=us-east-1
AWS_DEFAULT_REGION=us-east-1
OMES_AGENT_ONLY=true
OMES_JAVA_DIR=/opt/omes/current/app/java
OMES_FRONTEND_DIST=/opt/omes/current/app/frontend/dist
OMES_REPORT_BACKEND=s3
OMES_REPORT_BUCKET=private-omes-reports-example
OMES_REPORT_PREFIX=omes-reports
OMES_REPORT_KMS_KEY_ARN=arn:aws:kms:us-east-1:123456789012:key/replace-me
OMES_CORS_ORIGINS=https://omes.example.com
```

Set permissions and confirm the service account can write its data directory:

```sh
sudo chown root:omes /etc/omes/omes.env
sudo chmod 0640 /etc/omes/omes.env
sudo chown -R omes:omes /var/lib/omes
sudo -u omes test -w /var/lib/omes
sudo test -d /mnt/customer-share
```

With `OMES_AGENT_ONLY=true`, customer shares are not mounted on EC2 and `OMES_ALLOWED_ESTATE_ROOTS` is not needed. Configure roots only in the customer's local agent config. If direct EC2 scanning is used for a single isolated pilot instead, every configured root must exist at startup and be restricted to that one customer's authorized read-only share.

## 10. Configure Nginx and HTTPS

Create `/etc/nginx/sites-available/omes` and replace the hostname:

```nginx
server {
    listen 80;
    server_name omes.example.com;
  client_max_body_size 3m;

    location / {
        proxy_pass http://127.0.0.1:8080;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_connect_timeout 10s;
        proxy_read_timeout 300s;
    }
}
```

Enable the site and request a certificate after DNS points to the instance and inbound port 80 is reachable:

```sh
sudo ln -s /etc/nginx/sites-available/omes /etc/nginx/sites-enabled/omes
sudo nginx -t
sudo systemctl reload nginx
sudo certbot --nginx -d omes.example.com
sudo certbot renew --dry-run
```

Certbot updates the Nginx TLS configuration and schedules renewal. Keep Uvicorn bound to loopback; only Nginx should be able to reach port 8080. Forwarded headers are trusted only from the local Nginx proxy in the systemd command below.

## 11. Create the systemd Service

Create `/etc/systemd/system/omes.service`:

```ini
[Unit]
Description=OMES Access Estate Review
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=omes
Group=omes
WorkingDirectory=/opt/omes/current/app
EnvironmentFile=/etc/omes/omes.env
ExecStart=/opt/omes/current/.venv/bin/uvicorn review.api:app --host 127.0.0.1 --port 8080 --workers 1 --proxy-headers --forwarded-allow-ips=127.0.0.1
Restart=on-failure
RestartSec=5
UMask=0077
NoNewPrivileges=true
PrivateTmp=true

[Install]
WantedBy=multi-user.target
```

Install the unit and reload systemd. The first Actions deployment will enable and start it after installing a release:

```sh
sudo systemctl daemon-reload
```

The app's current catalog and queue design requires exactly one EC2 instance and one Uvicorn worker. Do not add a second instance or worker as a scaling shortcut.

## 12. Verify the Deployment

1. Check readiness from the instance: `curl -fsS http://127.0.0.1:8080/api/health/ready`.
2. Check the public HTTPS endpoint: `curl -fsS https://omes.example.com/api/health/ready`. It should return `{"status":"ready"}`.
3. Open the site in a browser. Create a test account, receive and complete SES email verification, sign in, and confirm the session cookie has `Secure`, `HttpOnly`, and `SameSite=Strict` attributes.
4. Scan a dedicated test directory containing non-sensitive sample Access databases. Confirm the job completes, reports appear, and the report objects are in the private S3 prefix with KMS encryption.
5. Grant and revoke a test entitlement using the commands in [AWS_DEPLOYMENT.md](AWS_DEPLOYMENT.md). Verify revocation ends existing sessions and blocks report access.
6. Verify inbound port 8080 and SSH are not reachable from the public internet. Confirm only the intended source networks can reach HTTPS.

If readiness fails, inspect `journalctl -u omes` and verify the data directory, `OMES_AGENT_ONLY` setting, S3 bucket/key/IAM permissions, SES identity/region, and installed Python/Java dependencies.

## 13. Trigger the First Deployment and Updates

After completing all bootstrap steps, configuring the environment file, Nginx/TLS, systemd unit, IAM role, GitHub OIDC environment variables, and read-only GitHub deploy key:

1. Open the repository's **Actions** tab and select **Deploy OMES to EC2**.
2. Select **Run workflow**, choose the `main` branch, and start it. Approve the deployment if GitHub prompts for a production environment reviewer.
3. The workflow assumes the AWS role through OIDC, sends the commit SHA to the instance using SSM, and waits for the deployment script's local readiness check. It fails if the command fails or does not complete within 15 minutes.
4. After the workflow succeeds, follow section 12 to verify the public HTTPS endpoint, SES signup, scanning, and S3 report access.
5. For each later server release, merge a reviewed pull request to `main`, open **Actions > Deploy OMES to EC2 > Run workflow**, select `main`, and run it. Publish a separately signed Windows agent package and update customers through their change process; deploying the server does not automatically update customer agents. Do not deploy unreviewed feature branches to production.

The deployment script creates `/opt/omes/releases/<full-commit-sha>`, installs that release's virtual environment from `requirements.txt`, switches `/opt/omes/current` atomically, restarts OMES, and checks `/api/health/ready`. If restart or readiness fails, it restores the prior release. Data in `/var/lib/omes` is not overwritten. Database migrations may not be reversible; back up before deploying changes that alter persistent schemas.

Install the initial version of `tools/deploy_ec2.sh` at `/usr/local/sbin/omes-deploy` during bootstrap. If that deployment script itself changes later, update the root-owned copy on EC2 through an authorized SSM session before relying on the new script behavior.

## 14. Install the Customer Windows Agent

This first agent version scans local or UNC-accessible Microsoft Access `.mdb` and `.accdb` files. It does not connect to SQL Server, Oracle, PostgreSQL, or other live database engines. Each OMES account is the tenant boundary. Use one shared login per customer company on the shared single-instance deployment: catalogs are under the account ID, agent tokens/jobs carry that account ID, and reports are stored under that account's report prefix. Do not create separate employee accounts expecting their data to be shared. This model does not provide SSO or per-employee audit attribution; defer customers requiring those controls until they are implemented.

1. Sign in to the customer's OMES account and use **Customer scan agents > Enroll agent**. Give the agent a name. Copy the generated configuration immediately; the bearer token is shown only once.
2. Edit the sample `roots` array for the Windows server. Each entry needs a unique `root_id`, a display `label`, and a local path or UNC path. Never put the path into the web form; paths remain in the local agent config and are not sent to AWS. The agent supports up to 25 roots per host and 5,000 Access files per root/job; split larger estates into narrower, non-overlapping configured roots.
3. Build the Windows package on a trusted Windows build host with the company's code-signing certificate installed in the current user's certificate store:

```powershell
.\tools\build_agent_windows.ps1 -CertificateThumbprint '<certificate-thumbprint>'
```

The output is `dist\omes-agent-windows.zip`. The script signs the executable and PowerShell installer/update scripts. Do not distribute an unsigned build; `-AllowUnsignedForDevelopment` is only for isolated internal testing. PyInstaller packages the scanner but does not make its code impossible to reverse engineer. Protect the signing certificate and private key in your organization's code-signing process.

4. On the customer's Windows Server, install Java 17 and make `java.exe` available in the system `PATH`. Create a dedicated domain service account (or another approved non-admin identity) with read-only NTFS/share access to only the configured Access folders and permission to run scheduled tasks. For UNC shares, use an account that can authenticate to that customer domain.
5. Extract the signed ZIP to a trusted local folder such as `C:\OMESAgentPackage`. Verify the signer before running either script:

```powershell
Get-AuthenticodeSignature .\omes-agent.exe
Get-AuthenticodeSignature .\install_agent_windows.ps1
Get-AuthenticodeSignature .\update_agent_windows.ps1
```

6. From elevated PowerShell, secure the token directory before saving the generated config. Replace the service account and publisher subject:

```powershell
.\install_agent_windows.ps1 -AgentPackage . -RunAsAccount 'CONTOSO\omes-scan' `
  -ExpectedSignerThumbprint '<certificate-thumbprint>' -PrepareOnly
```

Save the copied configuration as `C:\ProgramData\OMES Agent\agent.json`. The installer restricts this file to SYSTEM, local Administrators, and the configured agent account. It then protects the directory and registers a startup Scheduled Task running as that dedicated account with limited privileges. The task credential is stored by Windows Task Scheduler, not in the repository.
7. Run the same command without `-PrepareOnly`. Enter the matching service-account password when prompted. Ensure that account has the Windows “Log on as a batch job” right, read-only access to the configured roots, and outbound TCP 443 to the OMES HTTPS host. The agent needs no inbound firewall rule. The installer validates the expected Authenticode publisher and registers a limited-privilege Scheduled Task to start the agent at boot and restart it after failures.
8. Wait for the agent to appear online in the website. Confirm its root labels and database counts, click **Scan** for the approved root, and check the job status/report links. Source database bytes stay on the customer server; only sanitized scan metadata and relative file paths are sent to AWS. File names, relative paths, table/column names, timestamps, VBA summaries, and recommendations may still be sensitive; obtain the customer's approval for those fields.

Agent logs are written to `C:\ProgramData\OMES Agent\logs\agent.log`; they do not include the bearer token or absolute scan roots. For a signed agent update, extract the new signed package and run:

```powershell
.\update_agent_windows.ps1 -AgentPackage . -ExpectedSignerThumbprint '<certificate-thumbprint>'
```

The updater preserves the local token/config and rolls back the executable if replacement fails. Revoke a lost or compromised agent from the website; reenrolling creates a new token. Schedule updates through the customer's change process. The EC2 GitHub Actions workflow does not update customer agents automatically.

## 15. Backups, Monitoring, and First-Customer Cutover

- Use AWS Backup or an equivalent scheduled process for the encrypted EBS data volume, and enable S3 versioning. Define retention and access controls for backups.
- SQLite files need a consistent backup strategy. Quiesce/stop OMES before taking a volume snapshot unless you have implemented and tested an application-consistent SQLite backup procedure. Restore a backup into an isolated environment and test it before relying on it.
- Forward system logs to a protected log service, alert on service/readiness failures, disk usage, and backup failures, and review AWS billing alerts. These AWS services may add cost.
- On the first production startup after the account-verification migration, existing accounts are marked unverified once. Notify existing users ahead of cutover so they can use the resend-verification flow.
- Customer shares must be reachable and explicitly allowlisted. EC2 cannot scan a path on a user's laptop just because the browser submitted it.
- The runbook does not configure SSO/MFA, per-employee identities/attribution, multi-instance failover, or compliance certification. Confirm those customer requirements before a general enterprise launch; use one shared customer login only when the customer accepts that limitation.