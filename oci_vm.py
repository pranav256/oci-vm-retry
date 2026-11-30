"""Launch one Ubuntu VM, or recover it and show how to connect."""

import argparse
import datetime
import ipaddress
import json
import os
from pathlib import Path
import random
import sys
import time
import uuid

from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives.serialization import load_ssh_public_key
import oci


TARGETS = {
    "arm": ("VM.Standard.A1.Flex", "24.04", "OCI_INSTANCE_NAME", "streamlit-server", ""),
    "micro": ("VM.Standard.E2.1.Micro", "22.04", "OCI_INSTANCE_NAME_MICRO", "micro-server", "-micro"),
}
PENDING = 75
RETRY_SECONDS = 90
NETWORK_ERRORS = (oci.exceptions.RequestException, oci.exceptions.ConnectTimeout)


def all_results(call, *args, **kwargs):
    return oci.pagination.list_call_get_all_results(call, *args, **kwargs).data


def retryable(error):
    return isinstance(error, NETWORK_ERRORS) or (
        isinstance(error, oci.exceptions.ServiceError)
        and (error.status == 429 or error.status >= 500)
    )


def capacity_error(error):
    return (
        isinstance(error, oci.exceptions.ServiceError)
        and error.status >= 500
        and "capacity" in error.message.lower()
    )


def describe_error(error):
    if isinstance(error, oci.exceptions.ServiceError):
        return f"Oracle error {error.status} ({error.code}): {error.message} (request {error.request_id})"
    return f"{type(error).__name__}: {error}"


class VmRetry:
    def __init__(self, target, config):
        self.target = target
        self.shape, self.version, name_env, default_name, self.suffix = TARGETS[target]
        self.name = os.environ.get(name_env, default_name).strip()
        self.compartment = os.environ.get("OCI_COMPARTMENT_ID", "").strip()
        if not self.compartment or not self.name:
            raise ValueError("Set OCI_COMPARTMENT_ID and a nonempty instance name.")
        self.config = config
        self.identity = oci.identity.IdentityClient(config)
        self.compute = oci.core.ComputeClient(config)
        self.network = oci.core.VirtualNetworkClient(config)
        self.public_key = os.environ.get("OCI_SSH_PUBLIC_KEY", "").strip()
        self.ssh_cidr = str(ipaddress.IPv4Network(os.environ.get("OCI_SSH_CIDR", "0.0.0.0/0")))

    def preflight(self):
        try:
            load_ssh_public_key(self.public_key.encode("utf-8"))
        except (ValueError, TypeError, UnsupportedAlgorithm) as error:
            raise ValueError("OCI_SSH_PUBLIC_KEY must contain an OpenSSH public key, not a private/API key.") from error
        regions = all_results(self.identity.list_region_subscriptions, self.config["tenancy"])
        home = next((region.region_name for region in regions if region.is_home_region), None)
        if home != self.config["region"]:
            raise ValueError(f"Always Free compute requires your home region ({home}); check OCI_REGION/config.")
        images = self.compute.list_images(
            self.compartment, operating_system="Canonical Ubuntu",
            operating_system_version=self.version, shape=self.shape,
            sort_by="TIMECREATED", sort_order="DESC", limit=1,
        ).data
        if not images:
            raise ValueError(f"No Ubuntu {self.version} image is available for {self.shape}.")
        self.image = images[0].id
        self.domains = []
        for domain in all_results(self.identity.list_availability_domains, self.config["tenancy"]):
            shapes = all_results(
                self.compute.list_shapes, self.compartment, availability_domain=domain.name,
                image_id=self.image,
            )
            if any(shape.shape == self.shape for shape in shapes):
                self.domains.append(domain.name)
        if not self.domains:
            raise ValueError(f"{self.shape} is unavailable in this region for this image.")
        print(f"Target: {self.name} | {self.shape} | Ubuntu {self.version} | 50 GB boot disk")
        print(f"Home region: {home}. Supported availability domains: {', '.join(self.domains)}")
        print(f"Image: {self.image}")
        print("Shape support does not mean host capacity is currently available.")

    def existing_instance(self):
        matches = [instance for instance in all_results(
            self.compute.list_instances, self.compartment, display_name=self.name,
        ) if instance.lifecycle_state != "TERMINATED"]
        if len(matches) > 1:
            raise ValueError(f"Multiple instances named {self.name!r}; inspect them in OCI before retrying.")
        if matches and matches[0].shape != self.shape:
            raise ValueError(f"Existing instance {self.name!r} has a different shape; choose another name.")
        return matches[0] if matches else None

    def available(self, get_resource, resource_id):
        return oci.wait_until(
            self.network, get_resource(resource_id), "lifecycle_state", "AVAILABLE",
            max_wait_seconds=180, max_interval_seconds=5,
        ).data

    def ensure_network(self):
        supplied = os.environ.get("OCI_SUBNET_ID", "").strip()
        if supplied:
            subnet = self.network.get_subnet(supplied).data
            if subnet.prohibit_public_ip_on_vnic or subnet.availability_domain:
                raise ValueError("OCI_SUBNET_ID must be a public regional subnet to try every AD.")
            if subnet.lifecycle_state != "AVAILABLE":
                raise ValueError("OCI_SUBNET_ID is not AVAILABLE.")
            print("Using supplied subnet; its route and SSH rules must already allow a public connection.")
            return supplied
        models = oci.core.models
        vcns = all_results(self.network.list_vcns, self.compartment, display_name=f"retry-vcn{self.suffix}")
        vcns = [vcn for vcn in vcns if vcn.lifecycle_state != "TERMINATED"]
        if len(vcns) > 1:
            raise ValueError("Multiple retry VCNs found; set OCI_SUBNET_ID explicitly.")
        cidr = "10.0.0.0" if self.target == "arm" else "10.1.0.0"
        created_vcn = not vcns
        vcn = vcns[0] if vcns else self.network.create_vcn(models.CreateVcnDetails(
            compartment_id=self.compartment, display_name=f"retry-vcn{self.suffix}",
            cidr_block=f"{cidr}/16",
        )).data
        vcn = self.available(self.network.get_vcn, vcn.id)
        gateways = all_results(self.network.list_internet_gateways, self.compartment, vcn_id=vcn.id)
        gateways = [gateway for gateway in gateways if gateway.lifecycle_state != "TERMINATED"]
        gateway = gateways[0] if gateways else self.network.create_internet_gateway(models.CreateInternetGatewayDetails(
            compartment_id=self.compartment, vcn_id=vcn.id,
            display_name=f"retry-ig{self.suffix}", is_enabled=True,
        )).data
        gateway = self.available(self.network.get_internet_gateway, gateway.id)
        if not gateway.is_enabled:
            self.network.update_internet_gateway(gateway.id, models.UpdateInternetGatewayDetails(is_enabled=True))
        routes = self.network.get_route_table(vcn.default_route_table_id).data.route_rules
        default = next((route for route in routes if route.destination == "0.0.0.0/0"), None)
        if default and default.network_entity_id != gateway.id:
            raise ValueError("Retry VCN has a different default route; set OCI_SUBNET_ID to a working public subnet.")
        if not default:
            self.network.update_route_table(vcn.default_route_table_id, models.UpdateRouteTableDetails(
                route_rules=routes + [models.RouteRule(destination="0.0.0.0/0", network_entity_id=gateway.id)],
            ))
        security = self.network.get_security_list(vcn.default_security_list_id).data
        ingress = security.ingress_security_rules
        if created_vcn and self.ssh_cidr != "0.0.0.0/0":
            # Replace Oracle's default open SSH rule only on a VCN we just created.
            ingress = [rule for rule in ingress if not (
                rule.protocol == "6" and rule.source == "0.0.0.0/0" and rule.tcp_options
                and rule.tcp_options.destination_port_range
                and rule.tcp_options.destination_port_range.min == 22
                and rule.tcp_options.destination_port_range.max == 22
            )]
        has_ssh = any(
            rule.protocol == "6" and rule.source == self.ssh_cidr
            and (not rule.tcp_options or not rule.tcp_options.destination_port_range
                 or rule.tcp_options.destination_port_range.min <= 22 <= rule.tcp_options.destination_port_range.max)
            for rule in ingress
        )
        if not has_ssh:
            self.network.update_security_list(security.id, models.UpdateSecurityListDetails(
                ingress_security_rules=ingress + [models.IngressSecurityRule(
                    protocol="6", source=self.ssh_cidr,
                    tcp_options=models.TcpOptions(destination_port_range=models.PortRange(min=22, max=22)),
                )], egress_security_rules=security.egress_security_rules,
            ))
        subnets = all_results(self.network.list_subnets, self.compartment, vcn_id=vcn.id,
                              display_name=f"retry-subnet{self.suffix}")
        subnets = [subnet for subnet in subnets if subnet.lifecycle_state != "TERMINATED"]
        if len(subnets) > 1:
            raise ValueError("Multiple retry subnets found; set OCI_SUBNET_ID explicitly.")
        subnet = subnets[0] if subnets else self.network.create_subnet(models.CreateSubnetDetails(
            compartment_id=self.compartment, vcn_id=vcn.id, display_name=f"retry-subnet{self.suffix}",
            cidr_block=f"{cidr}/24", prohibit_public_ip_on_vnic=False,
            route_table_id=vcn.default_route_table_id, security_list_ids=[vcn.default_security_list_id],
        )).data
        subnet = self.available(self.network.get_subnet, subnet.id)
        if subnet.prohibit_public_ip_on_vnic or subnet.availability_domain:
            raise ValueError("Retry subnet must be public and regional; set OCI_SUBNET_ID explicitly.")
        if subnet.route_table_id != vcn.default_route_table_id or vcn.default_security_list_id not in subnet.security_list_ids:
            raise ValueError("Retry subnet has custom routing/security; set OCI_SUBNET_ID after verifying SSH access.")
        print(f"Network ready. SSH ingress: {self.ssh_cidr}. Existing rules preserved.")
        return subnet.id

    def launch(self, subnet, domain):
        models = oci.core.models
        details = models.LaunchInstanceDetails(
            compartment_id=self.compartment, display_name=self.name, availability_domain=domain,
            shape=self.shape, source_details=models.InstanceSourceViaImageDetails(
                image_id=self.image, boot_volume_size_in_gbs=50,
            ), create_vnic_details=models.CreateVnicDetails(subnet_id=subnet, assign_public_ip=True),
            metadata={"ssh_authorized_keys": self.public_key},
        )
        if self.target == "arm":
            details.shape_config = models.LaunchInstanceShapeConfigDetails(ocpus=1, memory_in_gbs=6)
        # The same target/AD keeps its token across job restarts after a lost response.
        token = uuid.uuid5(uuid.NAMESPACE_URL, f"{self.compartment}/{self.config['region']}/{self.name}/{self.shape}/{domain}/{self.image}/{subnet}/{self.public_key}").hex
        return self.compute.launch_instance(
            details, opc_retry_token=token, retry_strategy=oci.retry.NoneRetryStrategy(),
        ).data

    def connection(self, instance):
        result = {
            "instance_id": instance.id, "name": instance.display_name,
            "state": instance.lifecycle_state, "region": self.config["region"],
            "availability_domain": instance.availability_domain, "username": "ubuntu",
            "public_ip": None,
        }
        attachments = all_results(self.compute.list_vnic_attachments, self.compartment, instance_id=instance.id)
        for attachment in attachments:
            if attachment.lifecycle_state == "ATTACHED":
                vnic = self.network.get_vnic(attachment.vnic_id).data
                if vnic.is_primary:
                    result["public_ip"] = vnic.public_ip
                    break
        if result["public_ip"]:
            result["ssh_command"] = f'ssh -i "PATH_TO_YOUR_SSH_PRIVATE_KEY" ubuntu@{result["public_ip"]}'
        path = Path(f"instance-{self.target}.json")
        path.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
        print(f"Instance: {instance.id} | {instance.lifecycle_state}")
        if result["public_ip"]:
            print(f"Public IP: {result['public_ip']}\n{result['ssh_command']}")
        return result

    def wait_for_connection(self, instance, deadline):
        print(f"Recovering instance {instance.id}; no additional VM will be launched.")
        while True:
            instance = self.compute.get_instance(instance.id).data
            if instance.lifecycle_state not in ("PROVISIONING", "STARTING", "RUNNING"):
                raise ValueError(f"Instance is {instance.lifecycle_state}. Start or inspect it in OCI; no replacement launched.")
            result = self.connection(instance)
            if instance.lifecycle_state == "RUNNING" and result["public_ip"]:
                message = (
                    f"## Server ready\n\nPublic IP: `{result['public_ip']}`\n\n"
                    f"```text\n{result['ssh_command']}\n```\n\n"
                    "Replace PATH_TO_YOUR_SSH_PRIVATE_KEY with the local private key matching OCI_SSH_PUBLIC_KEY. "
                    "The OCI API private key is different. Ubuntu may need another minute to finish booting.\n"
                )
                print(message)
                summary = os.environ.get("GITHUB_STEP_SUMMARY")
                if summary:
                    with open(summary, "a", encoding="utf-8") as output:
                        output.write(message)
                return 0
            if instance.lifecycle_state == "RUNNING" and not result["public_ip"]:
                raise ValueError("Running instance has no public IP. Inspect its primary VNIC/subnet in OCI; no replacement launched.")
            if time.monotonic() >= deadline:
                print("Instance is still provisioning. Next run will recover this instance.")
                return PENDING
            time.sleep(min(15, max(0, deadline - time.monotonic())))

    def run(self, deadline):
        instance = self.existing_instance()
        if instance:
            return self.wait_for_connection(instance, deadline)
        self.preflight()
        subnet = self.ensure_network()
        attempt = 0
        domain_index = 0
        while time.monotonic() < deadline:
            instance = self.existing_instance()
            if instance:
                return self.wait_for_connection(instance, deadline)
            domain = self.domains[domain_index]
            attempt += 1
            timestamp = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
            print(f"[{timestamp}] Attempt {attempt} | {domain} | {self.shape}", flush=True)
            try:
                instance = self.launch(subnet, domain)
            except (oci.exceptions.ServiceError, *NETWORK_ERRORS) as error:
                if not retryable(error):
                    raise
                print(describe_error(error), flush=True)
                if capacity_error(error):
                    domain_index = (domain_index + 1) % len(self.domains)
                    if domain_index:
                        continue
                else:
                    print("Launch outcome may be uncertain. Checking existing instances and retrying the same AD/token.")
            else:
                return self.wait_for_connection(instance, deadline)
            remaining = deadline - time.monotonic()
            if remaining > 0:
                delay = min(RETRY_SECONDS + random.uniform(0, 15), remaining)
                print(f"Next attempt in {delay:.0f}s. No capacity guarantee.", flush=True)
                time.sleep(delay)
        print("Retry window ended. Still waiting for capacity; exit 75 allows the next workflow run.")
        return PENDING


def main(target="arm"):
    parser = argparse.ArgumentParser(description="Request one OCI Ubuntu VM and print its SSH connection details.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="Read-only credentials, home-region, key, image and AD checks")
    mode.add_argument("--status", action="store_true", help="Find an existing instance and show its IP; never launch")
    parser.add_argument("--max-runtime", type=int, default=19800, metavar="SECONDS")
    args = parser.parse_args()
    if args.max_runtime < 1:
        parser.error("--max-runtime must be positive")
    try:
        config = oci.config.from_file()
        oci.config.validate_config(config)
        client = VmRetry(target, config)
        if args.check:
            client.preflight()
            existing = client.existing_instance()
            print(f"Existing instance: {existing.id if existing else 'none'}")
            return 0
        if args.status:
            existing = client.existing_instance()
            if not existing:
                print(f"No active instance named {client.name!r} in {config['region']}.")
                return 1
            result = client.connection(existing)
            return 0 if result["state"] == "RUNNING" and result["public_ip"] else PENDING
        return client.run(time.monotonic() + args.max_runtime)
    except KeyboardInterrupt:
        print("Stopped. Rerun to recover any accepted launch before creating another VM.", file=sys.stderr)
        return 130
    except (oci.exceptions.ServiceError, *NETWORK_ERRORS) as error:
        print(f"Stopped: {describe_error(error)}", file=sys.stderr)
        if retryable(error):
            print("Temporary OCI failure. The next run will check existing resources before continuing.", file=sys.stderr)
            return PENDING
        print("Check OCI permissions, limits, region and network before starting again.", file=sys.stderr)
        return 1
    except (ValueError, OSError, oci.exceptions.ClientError) as error:
        print(f"Stopped: {error}", file=sys.stderr)
        return 1
