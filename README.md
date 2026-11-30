# OCI VM Retry

Create one Ubuntu server on an Oracle Cloud Always Free eligible shape, retry when capacity is unavailable, and get the public IP and SSH command when it is ready. Run locally or with the included GitHub Actions workflows.

| Command | Shape | Resources | OS |
| --- | --- | --- | --- |
| `python oci_retry.py` | `VM.Standard.A1.Flex` (ARM) | 1 OCPU, 6 GB RAM, 50 GB boot volume | Ubuntu 24.04 |
| `python oci_retry_micro.py` | `VM.Standard.E2.1.Micro` (x86) | Shared CPU, 1 GB RAM, 50 GB boot volume | Ubuntu 22.04 |

## Why a month of retries can still produce no server

An `Out of host capacity` response means Oracle has no capacity for that request. Retrying does not reserve a place in a queue or guarantee a server by any date. This project tries the availability domains that support the selected shape, leaves fault-domain placement to Oracle, and distinguishes capacity shortages from errors you need to fix. See [Oracle's capacity troubleshooting](https://docs.oracle.com/en-us/iaas/Content/Compute/Tasks/troubleshooting-out-of-host-capacity.htm).

Always Free compute must be created in your **home region**. Oracle currently documents an A1 allowance equivalent to **2 OCPUs and 12 GB RAM total per Always Free tenancy**, up to two Micro instances, and **200 GB of combined boot and block volumes in the home region**. Existing volumes, including retained volumes from deleted servers, count toward that storage budget. Check your account's usage before running both workflows. [Oracle Always Free resources](https://docs.oracle.com/en-us/iaas/Content/FreeTier/freetier_topic-Always_Free_Resources.htm)

## 1. Create and keep your SSH key

If you already configured `OCI_SSH_PUBLIC_KEY`, keep using its matching private key. Generating a new pair does not grant access to an existing server.

Otherwise, in Windows PowerShell:

```powershell
New-Item -ItemType Directory -Force "$env:USERPROFILE\.ssh" | Out-Null
ssh-keygen -t ed25519 -f "$env:USERPROFILE\.ssh\oci_server"
Get-Content "$env:USERPROFILE\.ssh\oci_server.pub"
```

Set `OCI_SSH_PUBLIC_KEY` to the complete `.pub` line. Keep `oci_server`, the **private SSH key**, on your computer and back it up securely. Do not overwrite an existing key at that path.

There are two separate key pairs:

| Key | Purpose | Where it belongs |
| --- | --- | --- |
| OCI API signing private key (`.pem`) | Allows the script to call Oracle APIs | Local OCI config or GitHub `OCI_PRIVATE_KEY` secret |
| SSH private key (`oci_server`) | Logs you in to Ubuntu | Your computer only |
| SSH public key (`oci_server.pub`) | Installed on the new server | `OCI_SSH_PUBLIC_KEY` |

The OCI API signing key cannot be used to SSH into the instance.

## 2. Configure and run

### Local run

Install Python 3.11 or newer and the pinned OCI SDK:

```powershell
python -m pip install -r requirements.txt
```

In the OCI Console, open your user profile's **Tokens and keys → API keys**, add an API key pair, and save the downloaded private key. Copy the user, tenancy, fingerprint and region values from its configuration snippet.

Create `$env:USERPROFILE\.oci\config` with your values:

```ini
[DEFAULT]
user=ocid1.user.oc1..YOUR_USER
fingerprint=YOUR_API_KEY_FINGERPRINT
tenancy=ocid1.tenancy.oc1..YOUR_TENANCY
region=YOUR_HOME_REGION
key_file=C:/Users/YOU/.oci/oci_api_key.pem
```

Keep the API private key at the `key_file` path. On Linux/macOS, use `~/.oci/config` and your private key's absolute path instead.

Set the required environment variables, then run the read-only check:

```powershell
$env:OCI_COMPARTMENT_ID = "ocid1.compartment.oc1..YOUR_COMPARTMENT"
$env:OCI_SSH_PUBLIC_KEY = Get-Content -Raw "$env:USERPROFILE\.ssh\oci_server.pub"
python oci_retry.py --check
```

The tenancy OCID can be used as the compartment ID when you want the root compartment. `--check` validates configuration, the public key and home region, then lists supported availability domains and the latest compatible Ubuntu image. It creates no cloud resources and does not prove that host capacity is available.

Start the selected target:

```powershell
python oci_retry.py
# Or, for the smaller x86 server:
python oci_retry_micro.py
```

Keep your computer running for local retries. Avoid running local and Actions launchers for the same target at the same time.

### GitHub Actions

Publish these project files to your own repository. A fork is not required. In **Settings → Secrets and variables → Actions**, add these seven repository secrets:

| Secret | Value |
| --- | --- |
| `OCI_USER` | User OCID from the API configuration snippet |
| `OCI_FINGERPRINT` | API signing key fingerprint |
| `OCI_TENANCY` | Tenancy OCID |
| `OCI_REGION` | Home region identifier, such as `ap-mumbai-1` |
| `OCI_PRIVATE_KEY` | Complete OCI API signing private key, including its BEGIN/END lines |
| `OCI_COMPARTMENT_ID` | Target compartment OCID, or tenancy OCID for root |
| `OCI_SSH_PUBLIC_KEY` | Complete public SSH key line from `oci_server.pub` |

Open **Actions → OCI ARM Retry** or **OCI Micro Retry**, enable the workflow if needed, and click **Run workflow**. Your computer can be off. The workflows run separately; starting both can create one of each server and consumes both sets of resources.

Each run waits for up to 330 minutes. Only a pending result starts another run. A ready server disables that target's workflow. Authentication, permission, quota and configuration failures stop visibly for you to fix. The built-in GitHub token handles relaying and disabling; no personal access token is needed. If GitHub stops the chain, start the workflow manually again.

## 3. Connect when the server is ready

The script waits for a running instance and public IP, then prints the IP and SSH command. It also saves `instance-arm.json` or `instance-micro.json`. In Actions, open the successful run's **Summary** for connection commands or download its `instance-arm` / `instance-micro` artifact.

To retrieve an existing target without launching anything:

```powershell
python oci_retry.py --status
# Or:
python oci_retry_micro.py --status
```

Use the reported public IP in Windows PowerShell, replacing `PUBLIC_IP`:

```powershell
ssh -i "$env:USERPROFILE\.ssh\oci_server" ubuntu@PUBLIC_IP
```

On Linux/macOS:

```bash
chmod 600 ~/.ssh/oci_server
ssh -i ~/.ssh/oci_server ubuntu@PUBLIC_IP
```

Use the **matching local private SSH key**. The placeholder key path in the saved command must be replaced with your actual file path. Ubuntu's login user is `ubuntu`; do not use `root`.

For a Streamlit app you have installed and started on the server, open a local tunnel:

```powershell
ssh -i "$env:USERPROFILE\.ssh\oci_server" -L 8501:localhost:8501 ubuntu@PUBLIC_IP
```

Keep that SSH session open and visit [localhost:8501](http://localhost:8501). The project provisions Ubuntu; it does not install Streamlit or deploy your application. The tunnel avoids opening port 8501 to the internet.

## Commands and optional settings

Both entrypoints accept the same flags:

| Flag | Behavior |
| --- | --- |
| `--check` | Read-only configuration and compatibility check |
| `--status` | Read-only lookup of an existing instance and connection details; never launches |
| `--max-runtime SECONDS` | Maximum wait per run; defaults to `19800` |

For local runs, these optional environment variables are available:

| Variable | Default / behavior |
| --- | --- |
| `OCI_INSTANCE_NAME` | ARM target name: `streamlit-server` |
| `OCI_INSTANCE_NAME_MICRO` | Micro target name: `micro-server` |
| `OCI_SUBNET_ID` | Reuse an existing regional public subnet instead of creating the managed network |
| `OCI_SSH_CIDR` | Source IPv4 CIDR for the managed SSH rule; defaults to `0.0.0.0/0`. On a new managed VCN, set your public IP plus `/32` to restrict SSH. Existing VCN rules are preserved; narrow any broader rules separately. |

An existing subnet must allow public IP assignment, have a route through an enabled internet gateway, and allow your computer to reach TCP port 22 through its security rules. Keep target names stable so reruns can find the server already created.

Exit codes are `0` for ready, `75` for pending capacity/provisioning or a temporary API/network failure, `1` for a fatal error, and `130` for interruption. Only `75` is relayed by Actions.

## Troubleshooting

| Symptom | What to check |
| --- | --- |
| Repeated capacity responses | No server has been allocated. All supported ADs are tried; Oracle must supply capacity. There is no guaranteed completion date. |
| Authentication or permission error | Check the API key, fingerprint, user/tenancy OCIDs and compartment permissions. Fix the error, then restart. |
| Quota or limit error | Review **Limits, Quotas and Usage**, existing instances and boot/block volumes. Retained boot volumes still consume storage; preserve any data you need before deleting resources. |
| SSH connection times out | Confirm the public IP, running state, internet-gateway route, TCP 22 security rules, and your current public IP if `OCI_SSH_CIDR` is restricted. Allow time for Ubuntu's first boot. |
| `Permission denied (publickey)` | Use `ubuntu` and the private key matching `OCI_SSH_PUBLIC_KEY`. Check which key SSH uses with `ssh -v -i PATH_TO_KEY ubuntu@PUBLIC_IP`. |
| SSH says the private key is too open | On Linux/macOS, run `chmod 600 PATH_TO_KEY`. On Windows, restrict the file's permissions to your user. |
| Lost SSH private key | It cannot be recovered from the public key or Actions artifact. Use OCI's supported instance recovery tools to install a new public key. |

Do not commit API credentials, private SSH keys, or local OCI configuration. The connection JSON contains server metadata and commands, never private keys.
