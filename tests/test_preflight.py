import contextlib
import io
import os
from types import SimpleNamespace as Item
import unittest
from unittest.mock import call, Mock, patch

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from oci_vm import VmRetry


def response(data):
    return Item(data=data, headers={}, status=200, request=None)


class PreflightTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        key = Ed25519PrivateKey.generate()
        cls.public_key = key.public_key().public_bytes(
            serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH,
        ).decode("ascii")
        cls.private_key = key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ).decode("ascii")

    def setUp(self):
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.enterContext(patch.dict(os.environ, {
            "OCI_COMPARTMENT_ID": "compartment",
            "OCI_SSH_PUBLIC_KEY": self.public_key,
        }, clear=True))
        self.identity = Mock()
        self.compute = Mock()
        self.network = Mock()
        self.enterContext(patch("oci_vm.oci.identity.IdentityClient", return_value=self.identity))
        self.enterContext(patch("oci_vm.oci.core.ComputeClient", return_value=self.compute))
        self.enterContext(patch("oci_vm.oci.core.VirtualNetworkClient", return_value=self.network))
        self.enterContext(patch("oci_vm.all_results", side_effect=lambda callback, *args, **kwargs: callback(*args, **kwargs).data))
        self.config = {"tenancy": "tenancy", "region": "home"}
        self.runner = VmRetry("arm", self.config)
        self.identity.list_region_subscriptions.return_value = response([
            Item(region_name="home", is_home_region=True),
        ])
        self.identity.list_availability_domains.return_value = response([
            Item(name="AD-1"), Item(name="AD-2"),
        ])
        self.compute.list_images.return_value = response([Item(id="latest-image")])

    def assert_no_create_calls(self):
        self.compute.launch_instance.assert_not_called()
        self.network.create_vcn.assert_not_called()
        self.network.create_subnet.assert_not_called()
        self.network.create_internet_gateway.assert_not_called()

    def test_valid_preflight_only_keeps_domains_supporting_target_shape(self):
        self.compute.list_shapes.side_effect = [
            response([Item(shape="VM.Standard.E2.1.Micro")]),
            response([Item(shape="VM.Standard.A1.Flex")]),
        ]

        self.runner.preflight()

        self.assertEqual(self.runner.image, "latest-image")
        self.assertEqual(self.runner.domains, ["AD-2"])
        self.assertEqual(self.compute.list_shapes.call_args_list, [
            call("compartment", availability_domain="AD-1", image_id="latest-image"),
            call("compartment", availability_domain="AD-2", image_id="latest-image"),
        ])
        image_filters = self.compute.list_images.call_args.kwargs
        self.assertEqual(image_filters["shape"], "VM.Standard.A1.Flex")
        self.assertEqual(image_filters["operating_system_version"], "24.04")
        self.assertEqual((image_filters["sort_by"], image_filters["sort_order"]), ("TIMECREATED", "DESC"))
        self.assert_no_create_calls()

    def test_wrong_home_region_stops_before_image_lookup_or_create(self):
        self.identity.list_region_subscriptions.return_value = response([
            Item(region_name="another-region", is_home_region=True),
        ])

        with self.assertRaisesRegex(ValueError, "home region"):
            self.runner.preflight()

        self.compute.list_images.assert_not_called()
        self.identity.list_availability_domains.assert_not_called()
        self.assert_no_create_calls()

    def test_invalid_or_private_ssh_key_stops_before_cloud_calls(self):
        for public_key in ("", "ssh-ed25519 not-base64", self.private_key):
            with self.subTest(key_kind="private" if public_key == self.private_key else "invalid"):
                self.runner.public_key = public_key
                with self.assertRaisesRegex(ValueError, "OpenSSH public key"):
                    self.runner.preflight()
                self.identity.list_region_subscriptions.assert_not_called()
                self.compute.list_images.assert_not_called()
                self.assert_no_create_calls()

    def test_micro_launch_uses_fixed_shape_and_fifty_gb_without_flex_config(self):
        runner = VmRetry("micro", self.config)
        runner.image = "micro-image"
        instance = Item(id="micro-instance")
        self.compute.launch_instance.return_value = response(instance)

        self.assertIs(runner.launch("subnet", "AD-1"), instance)

        request = self.compute.launch_instance.call_args.args[0]
        self.assertEqual(request.shape, "VM.Standard.E2.1.Micro")
        self.assertIsNone(request.shape_config)
        self.assertEqual(request.source_details.boot_volume_size_in_gbs, 50)
        self.assertEqual(request.source_details.image_id, "micro-image")
        self.assertEqual(request.metadata["ssh_authorized_keys"], self.public_key)


if __name__ == "__main__":
    unittest.main()
