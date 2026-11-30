import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace as Item
import unittest
from unittest.mock import Mock, patch

import oci
from oci_vm import PENDING, VmRetry, main


def service_error(status, code, message):
    return oci.exceptions.ServiceError(status, code, {}, message)


class VmRetryTests(unittest.TestCase):
    def setUp(self):
        self.output = contextlib.redirect_stdout(io.StringIO())
        self.output.__enter__()
        self.addCleanup(self.output.__exit__, None, None, None)
        self.runner = VmRetry.__new__(VmRetry)
        self.runner.target = "arm"
        self.runner.shape = "VM.Standard.A1.Flex"
        self.runner.name = "streamlit-server"
        self.runner.compartment = "compartment"
        self.runner.config = {"tenancy": "tenancy", "region": "home"}
        self.runner.public_key = "ssh-public-key"
        self.runner.image = "image"
        self.runner.domains = ["AD-1", "AD-2"]
        self.runner.compute = Mock()
        self.runner.network = Mock()
        self.runner.preflight = Mock()
        self.runner.ensure_network = Mock(return_value="subnet")
        self.runner.existing_instance = Mock(return_value=None)
        self.runner.wait_for_connection = Mock(return_value=0)
        self.instance = Item(id="instance", display_name="streamlit-server", lifecycle_state="RUNNING",
                             shape=self.runner.shape, availability_domain="AD-2")

    def test_capacity_tries_next_domain_and_uses_small_arm_request(self):
        self.runner.compute.launch_instance.side_effect = [
            service_error(500, "InternalError", "Out of host capacity"), Item(data=self.instance),
        ]
        self.assertEqual(self.runner.run(time.monotonic() + 30), 0)
        calls = self.runner.compute.launch_instance.call_args_list
        self.assertEqual([call.args[0].availability_domain for call in calls], ["AD-1", "AD-2"])
        request = calls[1].args[0]
        self.assertEqual(request.shape_config.ocpus, 1)
        self.assertEqual(request.shape_config.memory_in_gbs, 6)
        self.assertEqual(request.source_details.boot_volume_size_in_gbs, 50)
        self.assertTrue(request.create_vnic_details.assign_public_ip)

    def test_timeout_reuses_domain_and_token(self):
        self.runner.compute.launch_instance.side_effect = [
            oci.exceptions.RequestException("connection lost"), Item(data=self.instance),
        ]
        with patch("oci_vm.time.sleep"):
            self.assertEqual(self.runner.run(time.monotonic() + 30), 0)
        calls = self.runner.compute.launch_instance.call_args_list
        self.assertEqual([call.args[0].availability_domain for call in calls], ["AD-1", "AD-1"])
        self.assertEqual(calls[0].kwargs["opc_retry_token"], calls[1].kwargs["opc_retry_token"])

    def test_permanent_errors_stop_after_one_launch(self):
        for status, code in [(400, "LimitExceeded"), (401, "NotAuthenticated"), (404, "NotAuthorizedOrNotFound")]:
            with self.subTest(code=code):
                self.runner.compute.launch_instance.reset_mock()
                self.runner.compute.launch_instance.side_effect = service_error(status, code, "Fix this setting")
                with self.assertRaises(oci.exceptions.ServiceError):
                    self.runner.run(time.monotonic() + 30)
                self.runner.compute.launch_instance.assert_called_once()

    def test_existing_instance_skips_network_and_launch(self):
        self.runner.existing_instance.return_value = self.instance
        self.assertEqual(self.runner.run(time.monotonic() + 30), 0)
        self.runner.preflight.assert_not_called()
        self.runner.ensure_network.assert_not_called()
        self.runner.compute.launch_instance.assert_not_called()

    def test_reconciles_accepted_launch_after_timeout(self):
        self.runner.existing_instance.side_effect = [None, None, self.instance]
        self.runner.compute.launch_instance.side_effect = oci.exceptions.RequestException("response lost")
        with patch("oci_vm.time.sleep"):
            self.assertEqual(self.runner.run(time.monotonic() + 30), 0)
        self.runner.compute.launch_instance.assert_called_once()

    def test_pending_capacity_uses_relay_code(self):
        self.runner.compute.launch_instance.side_effect = service_error(500, "InternalError", "Out of host capacity")
        with patch("oci_vm.time.monotonic", side_effect=[0, 0, 0, 2]), patch("oci_vm.time.sleep"):
            self.assertEqual(self.runner.run(1), PENDING)
        self.assertEqual(self.runner.compute.launch_instance.call_count, 2)

    def test_ready_connection_is_saved_and_written_to_summary(self):
        self.runner.compute.get_instance.return_value = Item(data=self.instance)
        self.runner.network.get_vnic.return_value = Item(data=Item(is_primary=True, public_ip="192.0.2.10"))
        with tempfile.TemporaryDirectory() as directory:
            result_path = Path(directory) / "instance-arm.json"
            summary_path = Path(directory) / "summary.txt"
            with patch("oci_vm.Path", return_value=result_path), patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(summary_path)}), patch(
                "oci_vm.all_results", return_value=[Item(lifecycle_state="ATTACHED", vnic_id="vnic")]
            ):
                self.assertEqual(VmRetry.wait_for_connection(self.runner, self.instance, time.monotonic() + 30), 0)
            result = json.loads(result_path.read_text(encoding="utf-8"))
            self.assertEqual(result["ssh_command"], 'ssh -i "PATH_TO_YOUR_SSH_PRIVATE_KEY" ubuntu@192.0.2.10')
            self.assertNotIn("ssh-public-key", result_path.read_text(encoding="utf-8"))
            self.assertIn("ubuntu@192.0.2.10", summary_path.read_text(encoding="utf-8"))

    def test_repairs_partial_network_without_replacing_existing_rules(self):
        self.runner.suffix = ""
        self.runner.ssh_cidr = "0.0.0.0/0"
        self.runner.available = Mock(side_effect=lambda get, resource_id: get(resource_id).data)
        vcn = Item(id="vcn", lifecycle_state="AVAILABLE", default_route_table_id="routes", default_security_list_id="security")
        gateway = Item(id="gateway", lifecycle_state="AVAILABLE", is_enabled=True)
        subnet = Item(id="subnet", lifecycle_state="AVAILABLE", prohibit_public_ip_on_vnic=False,
                      availability_domain=None, route_table_id="routes", security_list_ids=["security"])
        old_route = oci.core.models.RouteRule(destination="10.2.0.0/16", network_entity_id="other")
        old_rule = oci.core.models.IngressSecurityRule(protocol="1", source="10.0.0.0/16")
        self.runner.network.get_vcn.return_value = Item(data=vcn)
        self.runner.network.create_internet_gateway.return_value = Item(data=gateway)
        self.runner.network.get_internet_gateway.return_value = Item(data=gateway)
        self.runner.network.get_route_table.return_value = Item(data=Item(route_rules=[old_route]))
        self.runner.network.get_security_list.return_value = Item(data=Item(id="security", ingress_security_rules=[old_rule], egress_security_rules=[]))
        self.runner.network.get_subnet.return_value = Item(data=subnet)
        with patch.dict(os.environ, {}, clear=True), patch("oci_vm.all_results", side_effect=[[vcn], [], [subnet]]):
            self.assertEqual(VmRetry.ensure_network(self.runner), "subnet")
        self.runner.network.create_vcn.assert_not_called()
        self.runner.network.create_internet_gateway.assert_called_once()
        routes = self.runner.network.update_route_table.call_args.args[1].route_rules
        self.assertIs(routes[0], old_route)
        rules = self.runner.network.update_security_list.call_args.args[1].ingress_security_rules
        self.assertIs(rules[0], old_rule)
        self.assertEqual(rules[1].tcp_options.destination_port_range.min, 22)

    def test_status_never_launches_or_runs_preflight(self):
        self.runner.existing_instance.return_value = self.instance
        self.runner.connection = Mock(return_value={"public_ip": "192.0.2.10", "state": "RUNNING"})
        with patch("oci_vm.VmRetry", return_value=self.runner), patch("oci_vm.oci.config.from_file"), patch(
            "oci_vm.oci.config.validate_config"
        ), patch("sys.argv", ["oci_retry.py", "--status"]):
            self.assertEqual(main("arm"), 0)
        self.runner.preflight.assert_not_called()
        self.runner.compute.launch_instance.assert_not_called()
        self.runner.connection.assert_called_once_with(self.instance)

    def test_new_vcn_replaces_default_ssh_rule_with_selected_source(self):
        self.runner.suffix = ""
        self.runner.ssh_cidr = "192.0.2.10/32"
        self.runner.available = Mock(side_effect=lambda get, resource_id: get(resource_id).data)
        vcn = Item(id="vcn", default_route_table_id="routes", default_security_list_id="security")
        gateway = Item(id="gateway", is_enabled=True)
        subnet = Item(id="subnet", prohibit_public_ip_on_vnic=False, availability_domain=None,
                      route_table_id="routes", security_list_ids=["security"])
        self.runner.network.create_vcn.return_value = Item(data=vcn)
        self.runner.network.get_vcn.return_value = Item(data=vcn)
        self.runner.network.create_internet_gateway.return_value = Item(data=gateway)
        self.runner.network.get_internet_gateway.return_value = Item(data=gateway)
        self.runner.network.get_route_table.return_value = Item(data=Item(route_rules=[]))
        default_ssh = oci.core.models.IngressSecurityRule(protocol="6", source="0.0.0.0/0",
            tcp_options=oci.core.models.TcpOptions(destination_port_range=oci.core.models.PortRange(min=22, max=22)))
        self.runner.network.get_security_list.return_value = Item(data=Item(
            id="security", ingress_security_rules=[default_ssh], egress_security_rules=[]))
        self.runner.network.create_subnet.return_value = Item(data=subnet)
        self.runner.network.get_subnet.return_value = Item(data=subnet)
        with patch.dict(os.environ, {}, clear=True), patch("oci_vm.all_results", side_effect=[[], [], []]):
            self.assertEqual(VmRetry.ensure_network(self.runner), "subnet")
        rules = self.runner.network.update_security_list.call_args.args[1].ingress_security_rules
        self.assertEqual([rule.source for rule in rules], ["192.0.2.10/32"])

    def test_stopped_instance_is_not_replaced(self):
        self.instance.lifecycle_state = "STOPPED"
        self.runner.compute.get_instance.return_value = Item(data=self.instance)
        with self.assertRaisesRegex(ValueError, "STOPPED"):
            VmRetry.wait_for_connection(self.runner, self.instance, time.monotonic() + 30)
        self.runner.compute.launch_instance.assert_not_called()

    def test_transient_status_error_is_relayed_but_auth_failure_is_not(self):
        for status, code, expected in [(429, "TooManyRequests", PENDING), (401, "NotAuthenticated", 1)]:
            with self.subTest(code=code), patch("oci_vm.VmRetry", return_value=self.runner), patch(
                "oci_vm.oci.config.from_file"
            ), patch("oci_vm.oci.config.validate_config"), patch("sys.argv", ["oci_retry.py", "--status"]), contextlib.redirect_stderr(io.StringIO()):
                self.runner.existing_instance.side_effect = service_error(status, code, "API response")
                self.assertEqual(main("arm"), expected)


if __name__ == "__main__":
    unittest.main()
