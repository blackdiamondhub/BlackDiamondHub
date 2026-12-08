"""M5 H2 test rig: a PetKit-style feeder connector the hub may command through (the execute transport),
an admin's "Allow control" of its feeder, and commands as accept would record them."""
import uuid
from datetime import timedelta

from django.utils import timezone

from appliances import bindings
from appliances.control import common, epoch, policy
from appliances.models import Command, CommandAttempt
from broker.models import AppInstall

from .test_m5_registry import DIGEST_A, EXT_ID


def container_setup(test, extension=None):
    """``test.admin`` and ``test.install``: a PetKit feeder connector that is a container from the start,
    with ``extension`` (default sensors only) approved and recorded for the admitted build, and the
    supervisor running that build. Its bindings then record the build and the token generation the
    connector signs its RPCs with, as a real install's do. (An install made in-process and turned into
    a container later keeps a binding signed for the old token: its RPCs are refused ``not_bound``.)"""
    from django.contrib.auth import get_user_model

    from appliances import registry
    from broker.tests.base import make_install, reset_broker

    from .base import supervisor_runs_admitted
    from .test_m5_registry import SENSORS_ONLY, ext, feeder_manifest

    reset_broker()
    test.addCleanup(reset_broker)
    test.admin = get_user_model().objects.create_user("stefan", is_staff=True)
    m = feeder_manifest(extensions=[ext(extension or SENSORS_ONLY)])
    test.install = make_install("petkit", manifest=m, runtime=AppInstall.CONTAINER, version="0.3.0",
                                manifest_fetched_at=timezone.now(), manifest_image=DIGEST_A,
                                admitted_image=DIGEST_A)
    registry.approve("petkit", DIGEST_A, m, test.admin)
    registry.record("petkit", DIGEST_A, m)
    supervisor_runs_admitted(test, answer_mapping=False)
    return test.install


def execute_ready(test, install, appliance, user, image=DIGEST_A, approve=True):
    """Make ``install`` a container connector whose verified manifest came from the build admitted for it
    (``policy.admitted_build``), the supervisor running that build, and (``approve``) the admin's live
    execute approval of ``appliance`` at its effective contract's authority."""
    from .base import supervisor_runs_admitted

    from appliances import registry

    AppInstall.objects.filter(pk=install.pk).update(runtime=AppInstall.CONTAINER, manifest_image=image,
                                                    admitted_image=image)
    install.refresh_from_db()
    # Its extensions approved for, and recorded against, that build (as admission would have).
    registry.approve(install.app_id, image, install.manifest, user)
    registry.record(install.app_id, image, install.manifest)
    supervisor_runs_admitted(test, answer_mapping=False)
    if approve:
        policy.approve(appliance.pk, user)
    return install


def authority(appliance):
    return policy.effective_authority(appliance)[1]


def sending(install, appliance, *, value=1, control="feed", send_in=timedelta(seconds=30), image=None,
            principal_class="admin", via="screen", confirmation=True, user_id=None, install_id=None):
    """An accepted execute command and its attempt in ``sending`` (claimed and handed off), with every
    field accept and the claim record: the authority digest, the confirmation of a screen control, the
    binding generation and epoch, the build the attempt was claimed for."""
    now = timezone.now()
    gen, ep = epoch.current(appliance.pk)
    held = bindings.capture(install, appliance.key)
    cmd = Command.objects.create(
        command_id=uuid.uuid4(), correlation_id=uuid.uuid4(), appliance_id=appliance.pk, binding_id=gen,
        contract=EXT_ID, control=control, value=value, kind="action", principal_class=principal_class, via=via,
        origin="ui", binding_gen=gen, auth_epoch=ep, transport=common.EXECUTE, state=common.ACCEPTED,
        authority=authority(appliance), confirmation_id=uuid.uuid4() if confirmation else None,
        user_id=user_id, install_id=install_id, issued_at=now, send_by=now + send_in,
        observe_by=now + send_in + timedelta(seconds=180))
    attempt = CommandAttempt.objects.create(
        attempt_id=uuid.uuid4(), command=cmd, n=1, binding_id=gen, mapping_version=0,
        image=(held.image if held is not None else "") if image is None else image,
        transport=common.EXECUTE, outcome=common.SENDING, claimed_at=now, send_by=now + send_in)
    return cmd, attempt


# -- S14 in a browser: the PetKit page asks the hub's sheet for "feed" ---------------------------------

#: The stand-in PetKit page: asks the shell for a screen confirmation and keeps each answer.
S14_PAGE = """<!doctype html><title>PetKit</title><p>PetKit</p>
<script>
window.replies = [];
window.addEventListener('message', function (e) {
  if (e.data && e.data.type === 'bdh.confirm.result') window.replies.push(e.data);
});
window.ask = function (rid, value) {
  parent.postMessage({bdh: 1, type: 'bdh.confirm', key: KEY, control: 'feed', value: value || 1, request_id: rid}, '*');
};
</script>"""


def serve_page(test, body):
    """A stand-in app page on its own port (another origin, as in production); stopped at cleanup."""
    from .test_consumer_browser import serve

    server = serve(body)
    test.addCleanup(server.server_close)
    test.addCleanup(server.shutdown)
    return server.server_address[1]


def s14_stage(test, user, app_id="petkit"):
    """A container PetKit connector with a page, its feeder registered and connected, execute-ready with
    the admin's Allow control. Returns ``(install, feeder, path)``: ``path`` is its hub shell page."""
    from appliances import connector_ops, registry
    from appliances.models import Appliance, ApplianceProposal
    from broker.tests.base import make_install, manifest, reset_broker, supervisor_runs_installs

    from .test_m5_registry import FEEDER, SENSORS_ONLY, ext

    reset_broker()
    test.addCleanup(reset_broker)

    holder = {}
    port = serve_page(test, lambda: S14_PAGE.replace("KEY", repr(holder.get("key", ""))))
    m = manifest(id=app_id, name="PetKit", kind="connector", appliance_types=[FEEDER, SENSORS_ONLY.id],
                 hooks=[], settings=[], settings_pages=[], extensions=[ext(SENSORS_ONLY)],
                 permissions=["appliances.report", "appliances.register"],
                 tiles=[{"title": "PetKit", "url": f"/{app_id}/", "url_name": f"{app_id}:index", "icon": "",
                         "section": "lodge", "subtitle": "", "order": 5, "modes": ["admin"]}])
    install = make_install(app_id, manifest=m, port=port, upstream=f"http://127.0.0.1:{port}",
                           runtime=AppInstall.CONTAINER, version="0.3.0", manifest_fetched_at=timezone.now(),
                           manifest_image=DIGEST_A, admitted_image=DIGEST_A)
    registry.record(app_id, DIGEST_A, m)
    from .base import supervisor_runs_admitted

    supervisor_runs_admitted(test, answer_mapping=False)
    from broker import tokens

    # As broker.rpc authenticates the connector's request: its current token generation and fingerprint.
    install.auth = (install.generation, tokens.fingerprint(
        tokens.app_token(tokens.settings.SECRET_KEY, install.app_id, install.generation)))
    connector_ops.register(install, set(m["permissions"]),
                           {"local_id": "d1", "type": FEEDER, "name": "Kitchen feeder"})
    feeder = connector_ops.connect(ApplianceProposal.objects.get(local_id="d1").pk, user)
    execute_ready(test, install, feeder, user)
    supervisor_runs_installs(test)  # and the hub shell serves its page to the signed-in admin
    holder["key"] = Appliance.objects.get(pk=feeder.pk).key
    return install, Appliance.objects.get(pk=feeder.pk), f"/apps/{app_id}/"


def open_sheet(test, path=None, rid="r1", value=1):
    """In the browser: (optionally load ``path``,) ask from inside the app frame, back to the hub page
    and wait for the sheet."""
    from selenium.webdriver.common.by import By
    from selenium.webdriver.support import expected_conditions as EC
    from selenium.webdriver.support.ui import WebDriverWait

    b = test.browser
    if path is not None:
        b.get(test.live_server_url + path)
    frame = WebDriverWait(b, 15).until(EC.presence_of_element_located((By.ID, "bdh-app-frame")))
    b.switch_to.frame(frame)
    WebDriverWait(b, 15).until(lambda d: d.execute_script("return !!window.ask"))
    b.execute_script("window.ask(arguments[0], arguments[1])", rid, value)
    b.switch_to.default_content()
    WebDriverWait(b, 15).until(lambda d: d.execute_script(
        "var s = document.getElementById('bdh-confirm'); return !!s && !s.hidden"))


def frame_replies(test):
    from selenium.webdriver.common.by import By

    b = test.browser
    b.switch_to.frame(b.find_element(By.ID, "bdh-app-frame"))
    try:
        return b.execute_script("return window.replies")
    finally:
        b.switch_to.default_content()
