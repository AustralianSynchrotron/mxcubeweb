# -*- coding: utf-8 -*-
import json
import logging
import math
import sys
from http import HTTPStatus
from time import sleep
from urllib.parse import urljoin
from uuid import UUID
from typing import Literal

import httpx
from flask_login import current_user
from mxcubecore import HardwareRepository as HWR
from mxcubecore.configuration.ansto.config import settings
from mxcubecore.model import queue_model_objects as qmo
from mxcubecore.model.lims_session import LimsSessionManager
from mxcubecore.HardwareObjects.ANSTO.common.data_layer import get_current_epn

from mxcubeweb.core.components.component_base import ComponentBase


class Lims(ComponentBase):
    def __init__(self, app, config):
        super().__init__(app, config)

    def new_sample_list(self):
        return {"sampleList": {}, "sampleOrder": []}

    def init_sample_list(self):
        self.sample_list_set(self.new_sample_list())

    def sample_list_set(self, sample_list):
        self.app.SAMPLE_LIST = sample_list

    def sample_list_set_order(self, sample_order):
        self.app.SAMPLE_LIST["sampleOrder"] = sample_order

    def sample_list_get(self, loc=None, current_queue=None):
        self.synch_sample_list_with_queue(current_queue)
        res = self.app.SAMPLE_LIST

        if loc:
            res = self.app.SAMPLE_LIST.get("sampleList").get(loc, {})

        return res

    def sample_list_sync_sample(self, lims_sample):
        lims_code = lims_sample.get("code", None)
        lims_location = lims_sample.get("lims_location")
        sample_to_update = None

        # LIMS sample has code, check if the code was read by SC
        if lims_code and self.app.sample_changer.sc_contents_from_code_get(lims_code):
            sample_to_update = self.app.sample_changer.sc_contents_from_code_get(
                lims_code
            )
        elif lims_location:
            # Asume that the samples have been put in the right place of the SC
            sample_to_update = self.app.sample_changer.sc_contents_from_location_get(
                lims_location
            )

        if sample_to_update:
            loc = sample_to_update["sampleID"]
            self.sample_list_update_sample(loc, lims_sample)

    def synch_sample_list_with_queue(self, current_queue=None):
        if not current_queue:
            current_queue = self.app.queue.queue_to_dict(include_lims_data=True)

        current_queue.get("sample_order", [])

        for loc, data in self.app.SAMPLE_LIST["sampleList"].items():
            if loc in current_queue:
                sample = current_queue[loc]

                # Don't synchronize, lims attributes from queue sample, if
                # they are already set by sc or lims
                if data.get("sampleName", ""):
                    sample.pop("sampleName")

                if data.get("proteinAcronym", ""):
                    sample.pop("proteinAcronym")

                # defaultSubDir and prefix are derived from proteinAcronym
                # and/or sampleName so make sure that those are removed from
                # queue sample so that they can be updated if changed.
                if data.get("proteinAcronym", "") or data.get("sampleName", ""):
                    sample.pop("defaultPrefix")
                    sample.pop("defaultSubDir")

                # Make sure that sample in queue is updated with lims information
                model, entry = self.app.queue.get_entry(sample["queueID"])
                model.set_from_dict(data)

                # Update sample location, location is Manual for free pin mode
                # in MXCuBE Web
                model.loc_str = data.get("sampleID", -1)
                model.free_pin_mode = data.get("location", "") == "Manual"

                self.sample_list_update_sample(loc, sample)

    def sample_list_update_sample(self, loc, sample):
        _sample = self.app.SAMPLE_LIST["sampleList"].get(loc, {})

        # If sample exists in sample list update it, otherwise add it
        if _sample:
            _sample.update(sample)
        else:
            self.app.SAMPLE_LIST["sampleList"][loc] = sample
            self.app.SAMPLE_LIST["sampleOrder"].append(loc)

        return self.app.SAMPLE_LIST["sampleList"].get(loc, {})

    def apply_template(self, params, sample_model, path_template):
        # Apply subdir template if used:
        if "{" in params.get("subdir", ""):
            if sample_model.crystals[0].protein_acronym:
                params["subdir"] = params["subdir"].format(
                    NAME=sample_model.get_name(),
                    ACRONYM=sample_model.crystals[0].protein_acronym,
                )
            else:
                stripped = params["subdir"][0 : params["subdir"].find("{")]
                params["subdir"] = stripped + sample_model.get_name()

            # The template was only applied partially if subdir ends with '-'
            # probably because either acronym or protein name is null in LIMS
            if params["subdir"].endswith("-"):
                params["subdir"] = sample_model.get_name()

        # Making sure that there are no ":" left from the sample name incase
        # no synchronisation with LIMS was done
        params["subdir"] = params["subdir"].replace(":", "-")

        if "{" in params.get("prefix", ""):
            sample = self.app.SAMPLE_LIST["sampleList"].get(sample_model.loc_str, {})
            prefix = self.get_default_prefix(sample)
            shape = params["shape"] if params["shape"] > 0 else ""
            params["prefix"] = params["prefix"].format(PREFIX=prefix, POSITION=shape)

            if params["prefix"].endswith("_"):
                params["prefix"] = params["prefix"][:-1]

        # mxcube web passes entire prefix as prefix, including reference, mad and wedge
        # prefix. So we strip those before setting the actual base_prefix.
        params["prefix"] = self.strip_prefix(path_template, params["prefix"])

    def strip_prefix(self, pt, prefix):
        """
        Strips the reference, wedge and mad prefix from a given prefix. For example
        removes ref- from the beginning and _w[n] and -pk, -ip, -ipp from the end.

        :param PathTemplate pt: path template used to create the prefix
        :param str prefix: prefix from the client
        :returns: stripped prefix
        """
        if (
            pt.reference_image_prefix
            and pt.reference_image_prefix == prefix[0 : len(pt.reference_image_prefix)]
        ):
            prefix = prefix[len(pt.reference_image_prefix) + 1 :]

        if pt.wedge_prefix and pt.wedge_prefix == prefix[-len(pt.wedge_prefix) :]:
            prefix = prefix[: -(len(pt.wedge_prefix) + 1)]

        if pt.mad_prefix and pt.mad_prefix == prefix[-len(pt.mad_prefix) :]:
            prefix = prefix[: -(len(pt.mad_prefix) + 1)]

        return prefix

    def get_session_manager(self) -> LimsSessionManager:
        return LimsSessionManager.parse_obj(json.loads(current_user.limsdata))

    def is_rescheduled_session(self, session):
        """
        Returns true is the session is rescheduled. That means that either currently is not the expected timeslot
        or because it is not in the expected beamline
        """
        return not (session.is_scheduled_beamline and session.is_scheduled_time)

    def allow_session(self, session):
        HWR.beamline.lims.allow_session(session)

    def select_session(self, session_id: str) -> bool:
        """
        param session_id : this is a identifier that could be proposal name or session_id depending of the type of LIMS login type
        """
        logging.getLogger("MX3.HWR").debug("select_session session_id=%s" % session_id)
        session = None

        # Selecting the active session in the LIMS object
        try:
            HWR.beamline.lims.set_active_session_by_id(session_id)
            session = HWR.beamline.lims.set_active_session_by_id(session_id)
            if session is None:
                raise "No session selected on LIMS"
        except BaseException as e:
            import traceback

            traceback.print_exc(file=sys.stdout)
            logging.getLogger("MX3.HWR").info(
                "No session candidate. Force signout. e=%s" % str(e)
            )
            self.app.usermanager.signout()
            return False

        if HWR.beamline.lims.is_user_login_type() and "Commissioning" in session.title:
            if hasattr(HWR.beamline.session, "set_in_commissioning"):
                HWR.beamline.session.set_in_commissioning(self.get_proposal_info())
                logging.getLogger("MX3.HWR").info(
                    "[LIMS] Commissioning proposal flag set."
                )

        HWR.beamline.session.proposal_code = session.code
        HWR.beamline.session.proposal_number = session.number
        HWR.beamline.session.session_id = HWR.beamline.lims.get_session_id()
        HWR.beamline.session.proposal_id = session.proposal_id
        HWR.beamline.session.set_session_start_date(session.start_date)

        logging.getLogger("MX3.HWR").info(
            "[LIMS] Selected session. proposal=%s session_id=%s.",
            session.proposal_name,
            session.session_id,
        )

        if self.is_rescheduled_session(session):
            logging.getLogger("MX3.HWR").info(
                "[LIMS] Session is rescheduled in time or beamline."
            )
            self.allow_session(session)

        if hasattr(HWR.beamline.session, "prepare_directories"):
            try:
                logging.getLogger("MX3.HWR").info(
                    "[LIMS] Creating data directories for proposal %s%s" % session.code,
                    session.number,
                )
                raise "To be implemented for those using prepare_directories"
                # HWR.beamline.session.prepare_directories(proposal_tuple)
            except Exception:
                logging.getLogger("MX3.HWR").info(
                    "[LIMS] Error creating data directories, %s" % sys.exc_info()[1]
                )

        # save selected proposal in users db

        current_user.selected_proposal = session.session_id
        self.app.usermanager.update_user(current_user)

        logging.getLogger("user_log").info(
            "[LIMS] Proposal selected session_id=%s.", session_id
        )

        return True

    def get_default_prefix(self, sample_data, generic_name=False):
        if isinstance(sample_data, dict):
            sample = qmo.Sample()
            sample.code = sample_data.get("code", "")
            sample.name = sample_data.get("sampleName", "").replace(":", "-")
            sample.location = sample_data.get("location", "").split(":")
            sample.lims_id = sample_data.get("limsID", -1)
            sample.crystals[0].protein_acronym = sample_data.get("proteinAcronym", "")
        else:
            sample = sample_data

        return HWR.beamline.session.get_default_prefix(sample, generic_name)

    def get_default_subdir(self, sample_data):
        return HWR.beamline.session.get_default_subdir(sample_data)

    def synch_with_lims(self, lims_name):
        # session_id is not used, so we can pass None as second argument to
        # 'db_connection.get_samples'

        # Try 3 times in case the robot client connection fails
        for _ in range(3):
            samples_info_list = HWR.beamline.sample_changer.refresh_puck_info()
            if not samples_info_list:
                logging.getLogger("MX3.HWR").info(
                    "[LIMS] No sample info retrieved from LIMS, retrying..."
                )
                sleep(0.5)
                continue

            break

        _sample_list = {}
        _sample_order = []
        for sample_info in samples_info_list:
            sample_location = sample_info.get("sampleLocation")
            puck_location = sample_info.get("containerSampleChangerLocation")
            if sample_location is None or puck_location is None:
                continue

            try:
                port_int = int(sample_location)
            except (TypeError, ValueError):
                continue

            # The UI filters samples by (cell_no, puck_no) and expects these to
            # match the SC contents tree (cell=1 for single-cell changers).
            cell_no = 1
            puck_no = 1
            container_loc_key = str(puck_location)
            try:
                basket = int(puck_location)
            except (TypeError, ValueError):
                basket = None
            else:
                if HWR.beamline.sample_changer.__class__.__TYPE__ in [
                    "Flex Sample Changer",
                    "FlexHCD",
                    "RoboDiff",
                ]:
                    cell_no = int(math.ceil((basket) / 3.0))
                    puck_no = basket - 3 * (cell_no - 1)
                    container_loc_key = f"{cell_no}:{puck_no}"
                else:
                    puck_no = basket

            sample_list_key = f"{container_loc_key}:{port_int:02d}"
            sample_name = sample_info.get("sampleName") or ""
            _sample_list[sample_list_key] = {
                "sampleID": sample_list_key,
                "location": sample_list_key,
                "sampleName": sample_name,
                "crystalUUID": sample_list_key,
                "proteinAcronym": "",
                "code": sample_info["code"],
                "limsID": sample_info.get("sampleId"),
                "loadable": True,
                "state": 0,
                "tasks": [],
                "type": "Sample",
                "cell_no": cell_no,
                "puck_no": puck_no,
                "hotPuck": bool(sample_info.get("hotPuck", False)),
                "locationDisplay": sample_info.get(
                    "locationDisplay", sample_list_key
                ),
                "defaultPrefix": sample_name,
                "defaultSubDir": sample_name + "/",
            }

            _sample_order.append(sample_list_key)

        self.app.SAMPLE_LIST = {
            "sampleList": _sample_list,
            "sampleOrder": _sample_order,
        }

        for sample_info in samples_info_list:
            sample_info["limsID"] = sample_info.pop("sampleId", None)
            sample_info["defaultPrefix"] = self.get_default_prefix(sample_info)
            sample_info["defaultSubDir"] = self.get_default_subdir(sample_info)

            sample_name = sample_info.get("sampleName")
            if not isinstance(sample_name, str) or not sample_name:
                continue

            try:
                basket = int(sample_info["containerSampleChangerLocation"])
            except (TypeError, ValueError, KeyError):
                continue
            else:
                if HWR.beamline.sample_changer.__class__.__TYPE__ in [
                    "Flex Sample Changer",
                    "FlexHCD",
                    "RoboDiff",
                ]:
                    cell = int(math.ceil((basket) / 3.0))
                    puck = basket - 3 * (cell - 1)
                    sample_info["containerSampleChangerLocation"] = "%d:%d" % (
                        cell,
                        puck,
                    )

            try:
                lims_location = sample_info[
                    "containerSampleChangerLocation"
                ] + ":%02d" % int(sample_info["sampleLocation"])
            except Exception:
                logging.getLogger("MX3.HWR").info(
                    "[LIMS] Could not parse sample loaction from"
                    " LIMS, (perhaps not set ?)"
                )
            else:
                sample_info["lims_location"] = lims_location

                self.sample_list_sync_sample(sample_info)

        return self.sample_list_get()


    def _get_visit_uuid_for_epn(self, client: httpx.Client, epn: str) -> UUID | None:
        """
        [ANSTO] Gets the visit UUID for a given EPN string

        Parameters
        ----------
        client : httpx.Client
            The HTTP client to use for the request
        epn : str
            The EPN string to filter by

        Returns
        -------
        UUID | None
            The visit UUID if found, None otherwise
        """
        r = client.get(
            urljoin(settings.DATA_LAYER_API, f"visits?by_identifier_starts_with={epn}")
        )
        if r.status_code != HTTPStatus.OK:
            logging.getLogger("user_level_log").warning(
                f"Failed to get visit info from the data layer API: {r.text}"
            )
            return None
        data = r.json()
        if len(data) == 0:
            logging.getLogger("user_level_log").error(
                f"No visit found starting with identifier {epn}"
            )
            return None
        if len(data) > 1:
            logging.getLogger("user_level_log").error(
                f"Multiple visits ({len(data)}) found with identifier {epn}"
            )
            return None
        return data[0]["uuid"]

    def _get_lab_uuids_for_visit(
        self, client: httpx.Client, visit_uuid: UUID
    ) -> list[int]:
        """
        [ANSTO] Gets the lab IDs associated with a visit

        Parameters
        ----------
        client : httpx.Client
            The HTTP client
        visit_uuid : UUID
            The visit UUID

        Returns
        -------
        list[int]
            The list of lab IDs associated with the visit
        """
        r = client.get(urljoin(settings.DATA_LAYER_API, f"visits/{visit_uuid}/labs"))
        if r.status_code != HTTPStatus.OK:
            logging.getLogger("user_level_log").warning(
                f"Failed to get lab info from the data layer API: {r.text}"
            )
            return []
        try:
            return [lab["uuid"] for lab in r.json()]
        except Exception:
            logging.getLogger("user_level_log").warning(
                f"Unexpected labs payload for visit {visit_uuid}: {r.text}"
            )
            return []

    def _get_lab_name(self, client: httpx.Client, lab_id: int) -> str | None:
        """
        [ANSTO] Gets the lab name for a given lab ID

        Parameters
        ----------
        client : httpx.Client
            The HTTP client
        lab_id : int
            The lab id

        Returns
        -------
        str | None
            The lab name if found, None otherwise
        """
        r = client.get(urljoin(settings.DATA_LAYER_API, f"labs/{lab_id}"))
        if r.status_code != HTTPStatus.OK:
            logging.getLogger("user_level_log").warning(
                f"Failed to get lab info from the data layer API: {r.text}"
            )
            return None
        return r.json().get("name")

    def _get_active_projects_for_lab(
        self, client: httpx.Client, lab_uuid: UUID
    ) -> list[tuple[str, int, UUID]]:
        """
        [ANSTO] Gets the active projects for a given lab id

        Parameters
        ----------
        client : httpx.Client
            The HTTP client
        lab_uuid : UUID
            The lab UUID

        Returns
        -------
        list[tuple[str, int, UUID]]
            A list of tuples containing the project name, ID, and UUID
        """

        r = client.get(
            urljoin(
                settings.DATA_LAYER_API,
                f"projects",
            ),
            params={"by_lab_uuid": lab_uuid, "by_status": "active"},
        )
        if r.status_code != HTTPStatus.OK:
            logging.getLogger("user_level_log").warning(
                f"Failed to get project names from the data layer API: {r.text}"
            )
            return []
        try:
            data = r.json()
            return [
                (item["name"], item["id"], UUID(item["uuid"])) for item in data
            ]
        except Exception:
            logging.getLogger("user_level_log").warning(
                f"Unexpected projects payload for lab {lab_uuid}: {r.text}"
            )
            return []

    def _get_project_paths(
        self, client: httpx.Client, project_uuid: UUID
    ) -> list[tuple[str, int, UUID]]:
        """
        [ANSTO] Gets the project paths for a given project UUID, including sub-projects

        Parameters
        ----------
        client : httpx.Client
            The HTTP client
        project_uuid : UUID
            The project UUID

        Returns
        -------
        list[tuple[str, int, UUID]]
            A list of tuples containing the project path, ID, and UUID
        """

        def build_paths(
            node: dict, prefix: str | None = None
        ) -> list[tuple[str, int, UUID]]:
            name = node.get("name", "")
            project_id = node.get("id")
            node_uuid = node.get("uuid")
            if not name or project_id is None or node_uuid is None:
                return []
            path = f"{prefix}/{name}" if prefix else name
            paths: list[tuple[str, int, UUID]] = [
                (path, project_id, UUID(node_uuid))
            ]
            for child in node.get("children", []) or []:
                paths.extend(build_paths(child, path))
            return paths

        r = client.get(
            urljoin(
                settings.DATA_LAYER_API,
                f"projects/{project_uuid}?include_children=true&include_parents=false",
            )
        )
        if r.status_code != HTTPStatus.OK:
            return []
        try:
            return build_paths(r.json())
        except Exception as e:
            logging.getLogger("HWR").warning(
                f"Failed to build path for project UUID {project_uuid}: {e}"
            )
            return []

    def get_labs_with_projects(self) -> list[dict[str, object]]:
        """
        [ANSTO] Build project paths per lab including sub-projects.

        Returns
        -------
        list[dict[str, object]]
                Example: [
                    {"id": "Lab A", "name": "Lab A", "projects": [{"id": 1, "uuid": "...", "name": "Parent/Child"}]} , ...
                ]
        """
        epn = get_current_epn()
        result: list[dict[str, object]] = []
        # Cache also as mapping of lab_name -> list[(path, id, uuid)] if needed elsewhere
        self.project_id_lab_name_map: dict[str, list[tuple[str, int, UUID]]] = {}

        with httpx.Client() as client:
            visit_uuid = self._get_visit_uuid_for_epn(client, epn)
            if visit_uuid is None:
                return []

            lab_uuids = self._get_lab_uuids_for_visit(client, visit_uuid)
            for lab_uuid in lab_uuids:
                lab_name = self._get_lab_name(client, lab_uuid)
                if not lab_name:
                    continue

                self.project_id_lab_name_map[lab_name] = []
                top_level = self._get_active_projects_for_lab(client, lab_uuid)
                for _, _, project_uuid in top_level:
                    paths = self._get_project_paths(client, project_uuid)
                    if paths:
                        self.project_id_lab_name_map[lab_name].extend(paths)

                if not self.project_id_lab_name_map[lab_name] and top_level:
                    self.project_id_lab_name_map[lab_name] = top_level

                # Convert to endpoint payload for this lab
                projects_payload = [
                    {"id": project_id, "uuid": str(project_uuid), "name": pname}
                    for (pname, project_id, project_uuid) in self.project_id_lab_name_map[
                        lab_name
                    ]
                ]
                result.append(
                    {"id": lab_name, "name": lab_name, "projects": projects_payload}
                )

        return result

    def add_hand_mounted_sample(
        self, project_uuid: str, sample_name: str, notes: str | None = None
    ) -> int:
        """
        [ANSTO] Adds a hand-mounted sample to the database.
        Only pins supported here. Wells are added via the
        prefect acquisition dialog boxes.

        Parameters
        ----------
        project_uuid : str
            The project UUID
        sample_name : str
            The name of the sample
        notes : str | None
            Optional notes

        Returns
        -------
        int
            The ID of the created sample
        """
        with httpx.Client() as client:
            visit_response = client.get(
                urljoin(
                    settings.DATA_LAYER_API,
                    "visits",
                ),
                params={"by_beamline": settings.BEAMLINE, "by_status": "active"},
            )
            if visit_response.status_code != HTTPStatus.OK:
                logging.getLogger("user_level_log").warning(
                    "Failed to get visit info from the data layer API:"
                    f" {visit_response.text}"
                )
                raise ValueError("Failed to get visit info from the LIMS")

            visit_response_json = visit_response.json()
            if len(visit_response_json) == 0:
                logging.getLogger("user_level_log").error(
                    f"No active visit found"
                )
                raise ValueError("No visit found in the LIMS")
            elif len(visit_response_json) > 1:
                logging.getLogger("user_level_log").error(
                    f"Multiple active visits ({len(visit_response_json)}) found"
                )
                raise ValueError("Multiple visits found in the LIMS")
            visit_uuid = visit_response_json[0]["uuid"]

            type = "sample_handmount_pin"
            endpoint = "/samples/handmount/pins"

            sample_dict = {
                "name": sample_name,
                "type": type,
                "project_uuid": project_uuid,
                "visit_uuid": visit_uuid,
            }
            if notes is not None:
                sample_dict["notes"] = notes

            response = client.post(
                urljoin(settings.DATA_LAYER_API, endpoint),
                json=[sample_dict],
            )
            if response.status_code != HTTPStatus.CREATED:
                logging.getLogger("user_level_log").error(
                    "Failed to add hand-mounted sample to the data layer API:"
                    f" {response.text}"
                )
                try:
                    msg = response.json().get("detail", "")
                except Exception:
                    msg = response.text
                raise ValueError(msg)

            response_payload = response.json()
            return response_payload[0]["id"]
