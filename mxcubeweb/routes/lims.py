# -*- coding: utf-8 -*-
import logging
from os.path import (
    isfile,
    join,
)
from subprocess import check_output

from flask import (
    Blueprint,
    Response,
    jsonify,
    render_template,
    request,
    send_file,
)
from mxcubecore import HardwareRepository as HWR
from mxcubecore.model import queue_model_objects as qmo

from . import signals


# Disabling C901 function is too complex (19)
def init_route(app, server, url_prefix):  # noqa: C901
    bp = Blueprint("lims", __name__, url_prefix=url_prefix)

    @bp.route("/synch_samples", methods=["POST"])
    @server.restrict
    def proposal_samples():
        try:
            lims_name = request.get_json().get("lims", None)
            res = jsonify(app.lims.synch_with_lims(lims_name))
        except Exception as ex:
            logging.getLogger("MX3.HWR").error(str(ex))
            res = (
                "Could not synchronize with LIMS",
                409,
                {
                    "Content-Type": "application/json",
                    "message": str(ex),
                },
            )

        return res

    @bp.route("/proposal", methods=["POST"])
    @server.restrict
    def set_proposal():
        """
        Set the selected proposal.
        """
        # proposal_number is the session identifier
        session_id = request.get_json().get("proposal_number", None)
        app.lims.select_session(session_id)

        return Response(status=200)

    @bp.route("/proposal", methods=["GET"])
    @server.restrict
    def get_proposal():
        """
        Return the currently selected proposal. (The proposal list is part of the login_res)
        """
        return jsonify({"Proposal": app.lims.get_proposal_info()})

    @bp.route("/labs_with_projects", methods=["GET"])
    @server.restrict
    def get_labs_with_projects():
        """Return labs with their associated projects from LIMS.

        Expected shape:
        [
            {"id": "Lab A", "name": "Lab A", "projects": [
                {"id": "Project X", "name": "Project X"}, ...
            ]},
        ]
        """
        try:
            data = app.lims.get_labs_with_projects()
            return jsonify(data or [])
        except Exception as ex:
            logging.getLogger("MX3.HWR").warning(
                f"Failed to load labs_with_projects: {ex}"
            )
            return jsonify([])

    @bp.route("/hand_mounted_sample", methods=["POST"])
    @server.restrict
    def create_hand_mounted_sample():
        """Create a hand-mounted sample in the LIMS.

        Request JSON:
          { "project_uuid": str, "sample_name": str, "notes": str | null }

        Response JSON:
          { "id": int }
        """
        try:
            body = request.get_json(force=True) or {}
            project_uuid = body.get("project_uuid")
            sample_name = body.get("sample_name")
            notes = body.get("notes")
            if not project_uuid or not sample_name:
                return (
                    "Missing 'project_uuid' or 'sample_name'",
                    409,
                    {
                        "Content-Type": "application/json",
                        "message": "Missing required fields",
                    },
                )

            sample_id = app.lims.add_hand_mounted_sample(
                project_uuid,
                sample_name,
                notes=notes,
            )
            return jsonify({"id": sample_id})
        except Exception as ex:
            logging.getLogger("MX3.HWR").error(str(ex))
            return (
                "Could not create hand-mounted sample",
                409,
                {"Content-Type": "application/json", "message": str(ex)},
            )

    def run_get_result_script(script_name, url):
        return check_output(["node", script_name, url], close_fds=True)

    def result_file_test(prefix):
        return isfile(join(server.flask.template_folder, prefix))

    def apply_template(name, data):
        try:
            r = jsonify({"result": render_template(name, data=data)})
        except Exception:
            r = jsonify({"result": "No results yet, processing ..."})

        return r

    @bp.route("/results", methods=["POST"])
    @server.restrict
    def get_results():
        """ """
        qid = request.get_json().get("qid", None)
        r = jsonify({"result": ""})

        if qid:
            model, entry = app.queue.get_entry(qid)
            data = app.queue.queue_to_dict([model], True)
            signals.update_task_result(entry)

            if isinstance(model, qmo.DataCollection):
                if result_file_test("data-collection-results.js"):
                    pass
                elif result_file_test("data-collection-results.html"):
                    r = apply_template("data-collection-results.html", data)

            elif isinstance(model, qmo.Characterisation) or isinstance(
                model, qmo.Workflow
            ):
                if result_file_test("characterisation-results.js"):
                    try:
                        url_list = data["limsResultData"]["workflow_result_url_list"]
                    except Exception as ex:
                        logging.getLogger("MX3.HWR").warning(
                            "Error retrieving wf url list, {0}".format(ex.message)
                        )
                        url_list = None

                    if url_list:
                        r = jsonify(
                            {
                                "result": run_get_result_script(
                                    join(
                                        server.template_folder,
                                        "characterisation-results.js",
                                    ),
                                    url_list[0],
                                )
                            }
                        )
                    else:
                        r = apply_template("data-collection-results.html", data)

                elif result_file_test("characterisation-results.html"):
                    r = apply_template("characterisation-results.html", data)

            elif isinstance(model, qmo.Workflow):
                pass
            elif isinstance(model, qmo.XRFSpectrum):
                pass
            elif isinstance(model, qmo.EnergyScan):
                pass
            else:
                pass

        return r

    return bp
