OMES Access Estate Review - Portable Windows Package

No Python, Java, or Node.js installation is needed on the target computer.

1. Extract the ZIP to a writable folder.
2. Open PowerShell in the extracted folder.
3. Run this command, replacing the folder with the location of your MDB/ACCDB files:

   powershell -ExecutionPolicy Bypass -File .\tools\run_portable_windows.ps1 -EstateRoot 'D:\agency-data\access'

To scan the bundled sample estate instead, omit -EstateRoot.
The app opens a local sign-in page at http://127.0.0.1:8080/.
Create an account to start a 24-hour trial for up to two Access databases.
Select a folder from the review console. The local catalog and reports are stored
under app\output\tenants; the app only listens on this computer by default.
Press Ctrl+C in PowerShell to stop it.

Development licensing is a workflow simulation, not tamper-proof licensing.
For AWS hosting, run the licensing/report API on a secured EC2 service with
OMES_ENV=production and a random OMES_SESSION_SECRET of at least 32 characters.
Set OMES_REPORT_BACKEND=s3 and OMES_REPORT_BUCKET; grant the EC2 instance role
least-privilege S3 access. Do not put AWS credentials in the portable client.
Configure OMES_EMAIL_FROM and Amazon SES in the AWS region used by the server
for production email verification. Enterprise contracts and invoicing are handled
outside OMES; an authorized EC2 operator grants access with:

   python -m cli.omes license grant --email customer@example.com --actor operator@example.com --reason "Contract ACME-42" --expires-at 2027-01-01T00:00:00Z

Omit --expires-at for an entitlement without a scheduled expiry. Revoke access
with the same command using the "revoke" action and a reason. Changes are recorded
in the licensing database. See AWS_DEPLOYMENT.md for the hosted setup.
Production scan roots must be explicitly configured with
OMES_ALLOWED_ESTATE_ROOTS. EC2 can scan customer network folders only when those
folders are reachable from EC2, such as through a customer-approved VPN.

The local trial protects the normal product workflow, not against a determined user
who controls the computer. Production licensing and report access must be enforced
by the trusted AWS service, not by a client-side secret.