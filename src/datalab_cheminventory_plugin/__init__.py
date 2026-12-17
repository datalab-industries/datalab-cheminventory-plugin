import datetime
import os
import tempfile
from importlib.metadata import version
from pathlib import Path
from typing import Any, Literal

import httpx2
import rich.progress
import rich.traceback
from datalab_api import DatalabClient, DuplicateItemError
from rich import print as pprint

from ._api import ChemInventoryAPI
from ._logging import CONSOLE, DEFAULT_LOG_LEVEL, LOG_LEVEL_ENV_VAR, LOGGER, setup_logging

rich.traceback.install(show_locals=False)

__version__ = version("datalab-cheminventory-plugin")

CUSTOM_ID_FIELD = "DataLab ID"
"""The custom field name in cheminventory that will be used to store the
immutable datalab refcode, where necessary.
"""

DEFAULT_LOCATION_NAME = "datalab"
"""A custom location to use for 'virtual' samples that have
been synced from datalab to cheminventory.
"""


class ChemInventoryDatalabSyncer:
    """A class to sync cheminventory with functionality for syncing datalab
    starting materials with cheminventory containers.

    The entrypoint `.sync()` will first loop through the cheminventory and add
    any missing items to datalab, where 'missing' is determined by:

        - if a datalab `item_id` that matches the cheminventory `container_id`,
        - if the cheminventory defines a `CUSTOM_ID_FIELD` (default:
          `DataLab ID`)ustom field, then this will be compared with the datalab
          `refcode`s. If it does not, this custom field will be defined for
          future use.

    Any SDS files will be downloaded from cheminventory and uploaded to datalab
    as media blocks attached to the given entry.

    Disposal is synced in both directions: containers deleted in cheminventory
    mark the corresponding datalab entry as disposed, and entries marked as
    disposed in datalab cause their linked active container to be deleted in
    cheminventory (cheminventory has no separate disposal concept; deleted
    containers remain restorable from its deleted containers list).

    The second part of the sync will loop through the datalab starting materials
    and add any missing items to cheminventory, where 'missing' is determined by
    the inverse of the above, plus:

        - if the datalab item_id or refcode matches any ID in the cheminventory
          'deleted containers' list. In this case, the datalab entry will be
          preserved by default.
        - if the datalab item_id matches a barcode in cheminventory, this will
          not be synced (as it indicates that there may already be duplicates
          between datalab and cheminventory).

    datalab entries will be synced to cheminventory containers, with defined
    substances if a CAS or name matches an existing substance, or a new
    "unknown" substance if not.
    The new container is labelled with the datalab item_id as its barcode,
    so that a later deletion in cheminventory can be
    matched back to the originating datalab entry and marked as disposed.
    Similarly, the cheminventory 'shelf' will be extracted from the datalab
    `location`, but in the case that there is no match, a placeholder location
    'datalab' will be used.

    The sync is intended to be idempotent; running multiple times without any
    changes in the source databases should lead to no changes.
    This can be tested with `dry_run=True`.

    """

    _cheminventory: ChemInventoryAPI | None = None
    datalab_api_url: str
    inventory_name: str
    inventory_number: int

    dry_run: bool = False
    """Whether to actually create items in datalab or cheminventory."""

    c2d_only: bool = False
    """Whether to only sync in one direction, from cheminventory to datalab."""

    skip_files: bool = False
    """Whether to skip downloading files from cheminventory."""

    _locations: list[dict[str, Any]] | None = None
    """Cache of cheminventory locations, to avoid repeated API calls."""

    def __init__(
        self,
        dry_run: bool = False,
        skip_files: bool = False,
        c2d_only: bool = False,
        inventory_number: int | None = None,
    ) -> None:
        datalab_api_url = os.getenv("DATALAB_API_URL")
        if datalab_api_url is None:
            raise ValueError("DATALAB_API_URL environment variable not set.")
        self.datalab_api_url = datalab_api_url

        self.dry_run = dry_run
        self.c2d_only = c2d_only
        self.skip_files = skip_files
        self._target_inventory = inventory_number

        self.inventory_number, self.inventory_name = self.cheminventory.initialize(
            target_inventory=self._target_inventory
        )
        LOGGER.info(
            "Connected to cheminventory inventory %r (%s)",
            self.inventory_name,
            self.inventory_number,
        )

    def sync(self):
        """Perform the two-way sync from cheminventory to datalab and back."""
        LOGGER.debug(
            "Starting sync with %s",
            f"{self.dry_run=}, {self.c2d_only=}, {self.skip_files=}",
        )
        cheminventory_ids, cheminventory_deleted_ids = self.sync_to_datalab(
            dry_run=self.dry_run, skip_files=self.skip_files
        )
        if not self.c2d_only:
            self.sync_to_cheminventory(
                dry_run=self.dry_run,
                existing_ids_or_refcodes=cheminventory_ids,
                deleted_ids_or_refcodes=cheminventory_deleted_ids,
            )

    @property
    def cheminventory(self) -> ChemInventoryAPI:
        """The cheminventory API wrapper, authenticated via
        the `CHEMINVENTORY_API_KEY` environment variable.

        """
        if self._cheminventory is None:
            self._cheminventory = ChemInventoryAPI()
        return self._cheminventory

    def get_inventory(self) -> dict:
        return self.cheminventory.post("/inventorymanagement/export")["rows"]

    def get_deleted_containers(self) -> dict:
        return self.cheminventory.post("/inventorymanagement/deletedcontainers/get")

    def list_linked_file_ids(
        self, substanceid: int, mimetypes: tuple[str] = ("application/pdf",)
    ) -> list[int]:
        """List linked file IDs for a substance, filtered by mimetype, without downloading."""
        if substanceid is None:
            raise ValueError("No substanceid provided.")
        return [
            entry["id"]
            for entry in self.cheminventory.post(
                "/filestore/getlinkedfiles", body={"substanceid": substanceid}
            )
            if entry["mimetype"] in mimetypes
        ]

    def download_file(self, file_id: int, dest_dir: Path | None = None) -> Path:
        """Download a single linked file to `dest_dir` (or a fresh tmpdir) as `<file_id>.pdf`."""
        if dest_dir is None:
            dest_dir = Path(tempfile.mkdtemp())
        file_url = str(self.cheminventory.post("/filestore/download", body={"fileid": file_id}))
        file_path = dest_dir / f"{file_id}.pdf"
        with httpx2.stream("GET", file_url, timeout=self.cheminventory.timeout) as response:
            with open(file_path, "wb") as file:
                for chunk in response.iter_bytes():
                    file.write(chunk)
        LOGGER.debug("Downloaded file %s.pdf to %s", file_id, dest_dir)
        return file_path

    def get_custom_fields(self) -> dict[str, str]:
        """Returns a mapping from custom field names to cheminventory custom field
        IDs (with the appropriate sf- or cf- prefix for substance or container fields,
        respectively).
        """
        custom_fields: dict[str, str] = {}

        fields = self.cheminventory.post(
            "/customfields/get", body={"inventory": self.inventory_number}
        )

        for field in fields.get("container", []):
            custom_fields[field["name"]] = f"cf-{field['id']}"
        for field in fields.get("substance", []):
            custom_fields[field["name"]] = f"sf-{field['id']}"

        return custom_fields

    def add_container_to_cheminventory(self, container: dict[str, Any]) -> None:
        """Add a container to the cheminventory."""

        self.cheminventory.post(
            "/container/add",
            body={"data": [container]},
        )

    def delete_container_in_cheminventory(self, container_id: int | str) -> bool:
        """Delete a container in cheminventory; cheminventory has no separate
        disposal concept, and deleted containers remain restorable via the
        deleted containers list.

        Returns:
            True if the container was deleted, False if `c2d_only` is set and
            the deletion was skipped.
        """
        if not self.c2d_only:
            self.cheminventory.post(
                "/container/delete",
                body={"containerid": [int(container_id)]},
            )
            return True

        return False

    def map_datalab_entry_to_cheminventory_container(
        self,
        entry: dict[str, Any],
        location_id: int,
        substance_id: int | None,
        custom_fields: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Map a datalab `starting_material` entry to a new cheminventory container."""
        container: dict[str, str | int | None] = {}
        container["name"] = entry.get("name")
        if container["name"] is None:
            container["name"] = "Unknown"

        if custom_fields and CUSTOM_ID_FIELD in custom_fields:
            # Get ID mapping of custom field for datalab ID
            container[f"{custom_fields[CUSTOM_ID_FIELD]}"] = entry["refcode"]

        # Label the container with the datalab item_id as its barcode, so that
        # if it is later deleted in cheminventory it can be matched back to the
        # originating datalab entry and marked as disposed there.
        container["barcode"] = entry["item_id"]

        if entry.get("date"):
            container["dateacquired"] = datetime.datetime.fromisoformat(entry["date"]).strftime(
                "%Y-%m-%d"
            )

        container["locationid"] = location_id
        container["substanceid"] = substance_id
        return container

    def map_inventory_row(
        self, row: dict[str, Any], custom_fields: dict[str, str] | None = None
    ) -> dict[str, Any]:
        """Maps a cheminventory row to a datalab starting material entry."""
        starting_material: dict[str, str | int | None] = {}
        starting_material["item_id"] = str(row["id"])
        starting_material["barcode"] = row["barcode"] or None
        starting_material["Container Name"] = row["name"]
        starting_material["Container Size"] = row["size"]
        starting_material["Supplier"] = row["supplier"]
        starting_material["Substance CAS"] = row["cas"]
        starting_material["GHS H-codes"] = row["hcodes"]
        starting_material["SMILES"] = row["smiles"]
        starting_material["Unit"] = row["unit"]
        starting_material["Molecular Formula"] = row["molecularformula"] or None
        starting_material["Molecular Weight"] = row["molecularweight"] or None
        starting_material["Location"] = row["location"]
        starting_material["Date Acquired"] = row["dateacquired"] or None
        starting_material["type"] = "starting_materials"
        starting_material["description"] = row["comments"] if row["comments"] != "None" else ""
        starting_material["status"] = "disposed" if row["disposed"] == "1" else "available"
        if starting_material["status"] == "disposed":
            LOGGER.debug("Mapping disposed container %s to datalab starting material", row["id"])

        if custom_fields:
            if CUSTOM_ID_FIELD in custom_fields:
                value = row.get(custom_fields[CUSTOM_ID_FIELD])
                if value and value not in ("None", "N/A"):
                    starting_material["refcode"] = value
            if "Identifying #" in custom_fields:
                value = row.get(custom_fields["Identifying #"])
                if value:
                    starting_material["description"] += f"\nIdentifying #: {value}"  # type: ignore
            if "Lot Number" in custom_fields:
                value = row.get(custom_fields["Lot Number"])
                if value:
                    starting_material["description"] += f"\nLot number: {value}"  # type: ignore
            if "Form type" in custom_fields:
                value = row.get(custom_fields["Form type"])
                if value:
                    starting_material["description"] += f"\nForm type: {value}"  # type: ignore

        return starting_material

    def get_substance_id(self, name: str, cas: str | None) -> int:
        """Looks up the substance ID for a given name and (optional) CAS number,
        returning the first matching ID.

        """
        if not cas:
            cas = "N/A"

        substances = self.cheminventory.post(
            "/container/getsubstance", body={"cas": cas, "name": name}
        )
        if not substances:
            raise ValueError("No substance found with {cas=} and {name=}.")

        # Get the first substance IDs
        return substances[0]["id"]

    def construct_locations_hierarchy(self) -> None:
        """Loop through any configured locations and flatten the list of names
        to match what is returned by the inventory export, setting the
        `_locations` attribute to a list of dicts with `id`, `name`, and `full_name` keys.

        """
        # This should be the only API route that returns a list directory under `data`,
        # so lets ignore the type hint for clarity elsewhere
        locations: list[dict] = self.cheminventory.post("/location/load")  # type: ignore

        id_to_location = {loc["id"]: loc for loc in locations}

        def _resolve_parents(loc, locations_by_id):
            if loc.get("parent") in (None, 0):
                return loc["name"]

            parent = locations_by_id.get(loc["parent"])
            if not parent:
                raise RuntimeError(
                    f"Location {loc['name']} has parent ID {loc['parent']} which was not found in the locations list."
                )

            return f"{_resolve_parents(parent, locations_by_id)} > {loc['name']}"

        for ind, loc in enumerate(locations):
            locations[ind]["full_name"] = _resolve_parents(loc, id_to_location) or loc["name"]

        self._locations = locations

    def get_location_id(self, name: str | None, use_default: bool = False) -> int:
        """Looks for a location with the given name in cheminventory,
        if missing, returns the ID of the default specified location in
        `DEFAULT_LOCATION_NAME`.

        Parameters:
            use_default: Whether to return the default location ID if no match is found.

        """
        if name is None:
            name = DEFAULT_LOCATION_NAME
        else:
            # Strip leading inventory name from location, since cheminventory exports locations as "Inventory > Location"
            name = ">".join(name.split(">")[1:]).strip()

        if self._locations is None:
            self.construct_locations_hierarchy()

        # Find virtual location called "datalab" in list
        for location in self._locations:  # type: ignore
            if location["full_name"] == name:
                return location["id"]

        if use_default:
            for location in self._locations:  # type: ignore
                if location["full_name"] == DEFAULT_LOCATION_NAME:
                    return location["id"]

        raise ValueError(
            f"No location matching {name!r} or {DEFAULT_LOCATION_NAME!r} found in cheminventory."
        )

    def set_custom_field(
        self,
        name: str,
        type_: Literal["text", "multilinetext", "number", "date", "url", "dropdown", "tags"],
        field_type: Literal["container", "substance"] = "container",
    ) -> None:
        """Creates a custom field in cheminventory with the given name and type."""
        self.cheminventory.post(
            "/customfields/save",
            body={
                "id": 0,
                "name": name,
                "type": type_,
                "fieldtype": field_type,
                "scope": "inventory",  # Not documented but was required to get this to work
            },
        )

    def sync_to_cheminventory(
        self,
        existing_ids_or_refcodes: set[str],
        deleted_ids_or_refcodes: set[str],
        dry_run: bool = True,
    ) -> None:
        """Fetch inventory and upload to cheminventory, syncing
        only those items that have IDs that do not match the existing IDs.

        Parameters:
            existing_ids_or_refcodes: A set of item IDs that were already found in cheminventory.

        """

        # get the custom field definitions from cheminventory
        custom_fields = self.get_custom_fields()
        if CUSTOM_ID_FIELD not in custom_fields:
            if not dry_run:
                self.set_custom_field(CUSTOM_ID_FIELD, "text", "container")
                custom_fields = self.get_custom_fields()

        found: int = 0

        # get datalab entries
        with DatalabClient(self.datalab_api_url) as datalab_client:
            datalab_client.headers["User-Agent"] = self.cheminventory.user_agent

            datalab_inventory = datalab_client.get_items(item_type="starting_materials")
            for entry in rich.progress.track(
                datalab_inventory,
                description="Exporting datalab inventory to cheminventory",
                console=CONSOLE,
            ):
                if (
                    str(entry["item_id"]) not in existing_ids_or_refcodes
                    and entry.get("refcode") not in existing_ids_or_refcodes
                    and str(entry["item_id"]) not in deleted_ids_or_refcodes
                    and entry.get("refcode") not in deleted_ids_or_refcodes
                ):
                    found += 1
                    # map datalab entry to cheminventory container
                    substance_id = None
                    location_id: int = 1
                    if not dry_run:
                        substance_id = self.get_substance_id(entry["name"], entry.get("CAS"))

                    try:
                        location_id = self.get_location_id(entry.get("location"))
                    except ValueError:
                        LOGGER.warning(
                            "Skipping %s/%s: location %r not found in cheminventory",
                            entry["name"],
                            entry["item_id"],
                            entry.get("location"),
                        )
                        found -= 1
                        continue

                    if entry.get("status") == "disposed":
                        LOGGER.debug(
                            "Skipping %s/%s: marked as disposed in datalab",
                            entry["name"],
                            entry["item_id"],
                        )
                        found -= 1
                        continue

                    elif entry.get("status") != "available":
                        LOGGER.warning(
                            "Skipping %s/%s: status %r not recognized",
                            entry["name"],
                            entry["item_id"],
                            entry.get("status"),
                        )
                        found -= 1
                        continue

                    container = self.map_datalab_entry_to_cheminventory_container(
                        entry,
                        custom_fields=custom_fields,
                        location_id=location_id,
                        substance_id=substance_id,
                    )
                    if not dry_run:
                        # add container to cheminventory
                        self.add_container_to_cheminventory(container)
                        LOGGER.info(
                            "Added container %r (%s) to cheminventory",
                            container["name"],
                            entry["item_id"],
                        )
                    else:
                        LOGGER.info(
                            "[dry run] Would add container %r (%s) to cheminventory",
                            container["name"],
                            entry["item_id"],
                        )
                        LOGGER.debug("[dry run] Full datalab entry: %s", entry)

        LOGGER.info("Found %d datalab items to add to cheminventory", found)

    def get_deleted_inventory_ids(self) -> set[str]:
        """Returns the set of deleted container IDs and barcodes from cheminventory.

        Barcodes are included as containers synced from datalab carry the
        datalab item_id as their barcode, so this set can be checked against
        both datalab item IDs and refcodes.

        """
        deleted_containers = self.cheminventory.post("/inventorymanagement/deletedcontainers/get")
        deleted_ids: set[str] = set()
        for d in deleted_containers:
            if d.get("id") is not None:
                deleted_ids.add(str(d["id"]))
            if d.get("barcode"):
                deleted_ids.add(str(d["barcode"]))
        return deleted_ids

    def sync_to_datalab(
        self, collection_id: str | None = None, dry_run: bool = True, skip_files: bool = False
    ) -> tuple[set[str], set[str]]:
        """Fetch inventory and upload to datalab, updating items that already exist.

        Parameters:
            collection_id: Put the synced items into the given collection.
            dry_run: Whether to actually update datalab entries.
            skip_files: Whether to skip downloading files from cheminventory.

        Returns:
            A set of item IDs that were found in cheminventory.

        """
        if dry_run:
            LOGGER.info("Dry run: no datalab items will be created or updated")

        ids_found = set()

        with DatalabClient(self.datalab_api_url) as datalab_client:
            datalab_client.headers["User-Agent"] = self.cheminventory.user_agent

            successes = 0
            failures = 0
            updated = 0
            deleted = 0
            total = 0

            custom_fields = self.get_custom_fields()

            ids_deleted = self.get_deleted_inventory_ids()

            inventory = self.get_inventory()
            for row in rich.progress.track(
                inventory, description="Importing cheminventory", console=CONSOLE
            ):
                entry = self.map_inventory_row(row, custom_fields=custom_fields)
                file_ids: list[int] = []
                if not dry_run and not skip_files:
                    file_ids = self.list_linked_file_ids(row["substanceid"])

                # Accumulate cheminventory container IDs to avoid duplication
                ids_found.add(str(entry["item_id"]))

                # Refcodes currently get dropped when making a new starting material,
                # so we need to manually check if it exists already
                # This should be an edge case, as only items originating from datalab in the first instance
                # will have this refcode available.
                # If the refcode exists, then set the item ID from the refcode instead.
                if entry.get("refcode"):
                    ids_found.add(str(entry["refcode"]))
                    try:
                        item = datalab_client.get_item(refcode=entry["refcode"])
                        if item:
                            # Refcode suffixes are random and unrelated to the
                            # item_id, so take the real item_id from the match
                            entry["item_id"] = item["item_id"]
                    except Exception:
                        pass

                # In a previous life, cheminventory sync used barcodes or randomly created IDs when
                # syncing to datalab. We need to also detect this scenario; i.e., if the item has a barcode,
                # does it match an existing barcoded entry in datalab?
                if entry.get("barcode"):
                    ids_found.add(str(entry["barcode"]))
                    try:
                        item = datalab_client.get_item(item_id=entry["barcode"])
                        if item:
                            entry["item_id"] = entry["barcode"]
                    except Exception:
                        pass

                existing_fnames = set()
                total += 1
                if dry_run:
                    LOGGER.debug(
                        "[dry run] Would sync datalab item %s (barcode %s)",
                        entry.get("item_id"),
                        entry.get("barcode"),
                    )
                else:
                    try:
                        try:
                            datalab_client.create_item(
                                entry["item_id"],
                                entry["type"],
                                entry,
                                collection_id=collection_id,
                            )

                            successes += 1
                            LOGGER.info(
                                "Created datalab item %s (barcode %s)",
                                entry.get("item_id"),
                                entry.get("barcode"),
                            )
                        except DuplicateItemError:
                            # If the item already exists, pull it and see if it needs to be updated
                            existing_item = datalab_client.get_item(entry["item_id"])
                            if existing_item["type"] != entry["type"]:
                                raise ValueError(
                                    f"Item {entry['item_id']} already exists with type {existing_item['type']}, but we are trying to create it with type {entry['type']}."
                                )

                            # datalab disposal wins over an active cheminventory container:
                            # delete the container (still restorable from the deleted
                            # containers list) rather than reverting the datalab status
                            if (
                                existing_item.get("status") == "disposed"
                                and entry["status"] != "disposed"
                            ):
                                self.delete_container_in_cheminventory(row["id"])
                                deleted += 1
                                LOGGER.info(
                                    "Deleted cheminventory container %s: datalab item %s is disposed",
                                    row["id"],
                                    entry["item_id"],
                                )
                                continue

                            response = datalab_client.update_item(
                                entry["item_id"],
                                entry,
                            )
                            if response["status"] != "success":
                                raise RuntimeError(f"Failed to update item: {response['message']}")

                            unchanged = response.get("unchanged", False)

                            if unchanged:
                                LOGGER.debug(
                                    "No changes to datalab item %s (barcode %s)",
                                    entry.get("item_id"),
                                    entry.get("barcode"),
                                )
                            else:
                                updated += 1
                                LOGGER.info(
                                    "Updated datalab item %s (barcode %s)",
                                    entry.get("item_id"),
                                    entry.get("barcode"),
                                )

                            existing_fnames = {f["original_name"] for f in existing_item["files"]}

                        ids_to_download = [
                            fid for fid in file_ids if f"{fid}.pdf" not in existing_fnames
                        ]
                        for fid in ids_to_download:
                            f = self.download_file(fid)
                            file_resp = datalab_client.upload_file(entry["item_id"], f)
                            datalab_client.create_data_block(
                                item_id=entry["item_id"],
                                block_type="media",
                                file_ids=file_resp["file_id"],
                            )
                            LOGGER.debug(
                                "Attached file %s.pdf to datalab item %s (barcode %s)",
                                fid,
                                entry.get("item_id"),
                                entry.get("barcode"),
                            )

                    except Exception as e:
                        failures += 1
                        LOGGER.error(
                            "Failed to sync datalab item %s (barcode %s): %s",
                            entry.get("item_id"),
                            entry.get("barcode"),
                            e,
                        )
                        LOGGER.debug("Traceback for %s", entry.get("item_id"), exc_info=True)

            if dry_run:
                LOGGER.info("[dry run] Found %d cheminventory containers", total)
            else:
                LOGGER.info(
                    "Synced %d cheminventory containers to datalab: "
                    "%d created, %d updated, %d containers deleted, %d failed",
                    total,
                    successes,
                    updated,
                    deleted,
                    failures,
                )
                if failures:
                    LOGGER.warning("%d items failed to sync to datalab", failures)

            disposals = 0
            unmatched = 0
            for row in rich.progress.track(
                self.get_deleted_containers(),
                description="Checking deleted containers",
                console=CONSOLE,
            ):
                # If the item already exists, pull it and see if it needs to be updated -- need to check both ID and barcode as before
                container_id = row.get("id")
                barcode = row.get("barcode")
                existing_item = None
                found_id = None

                try:
                    existing_item = datalab_client.get_item(container_id)
                    found_id = container_id
                except Exception:
                    continue

                if existing_item and found_id:
                    already_disposed = existing_item.get("status") == "disposed"
                    item_data = {"status": "disposed"}

                    if not dry_run:
                        try:
                            response = datalab_client.update_item(
                                found_id,
                                item_data,
                            )
                        except Exception as e:
                            LOGGER.error("Failed to dispose datalab item %s: %s", found_id, e)
                            LOGGER.debug("Traceback for %s", found_id, exc_info=True)
                            continue

                    if already_disposed:
                        # Nothing actually changed, so keep this out of the INFO stream
                        LOGGER.debug(
                            "datalab item %s was already disposed (container %s)",
                            found_id,
                            container_id,
                        )
                    else:
                        disposals += 1
                        LOGGER.info(
                            "%sDisposed datalab item %s: container %s was deleted in cheminventory",
                            "[dry run] " if dry_run else "",
                            found_id,
                            container_id,
                        )

                else:
                    unmatched += 1
                    LOGGER.debug(
                        "Deleted cheminventory container %s (barcode %s) has no datalab item",
                        container_id,
                        barcode,
                    )

            LOGGER.info(
                "Checked deleted cheminventory containers: %d datalab items disposed, "
                "%d containers with no datalab item",
                disposals,
                unmatched,
            )

        return ids_found, ids_deleted


def _status(inventory_number: int | None = None) -> None:
    """Print a summary of the connected cheminventory without contacting datalab.

    This is a report rather than a running process, so it is printed to stdout
    directly; only the diagnostics around it go through the logger.
    """
    api = ChemInventoryAPI()
    active, others = api.list_inventories()
    pprint(f"[green]Default inventory:[/green] {active[1]} ({active[0]})")
    if others:
        pprint(f"[green]Other accessible inventories ({len(others)}):[/green]")
        for inv_id, inv_name in others:
            pprint(f"    {inv_name} ({inv_id})")

    resolved_id, resolved_name = api.initialize(target_inventory=inventory_number)
    pprint(f"\n[green]Querying:[/green] {resolved_name} ({resolved_id})")

    # NB. the multi-inventory cross-talk warning is emitted by
    # `ChemInventoryAPI.initialize` above, so is not repeated here.

    inventory = api.post("/inventorymanagement/export")["rows"]
    deleted = api.post("/inventorymanagement/deletedcontainers/get")

    active_rows = [row for row in inventory if str(row.get("disposed", "0")) != "1"]
    disposed = [row for row in inventory if str(row.get("disposed", "0")) == "1"]

    locations: dict[str, int] = {}
    for row in active_rows:
        loc = row.get("location") or "(no location)"
        locations[loc] = locations.get(loc, 0) + 1

    pprint(
        f"[green]Containers:[/green] {len(inventory)} total, "
        f"{len(active_rows)} active, {len(disposed)} disposed"
    )
    pprint(f"[green]Deleted containers:[/green] {len(deleted)}")
    pprint(f"[green]Active locations:[/green] {len(locations)}")
    for loc, count in sorted(locations.items(), key=lambda kv: -kv[1])[:10]:
        pprint(f"  {count:>5}  {loc}")


def _main():
    import argparse

    parser = argparse.ArgumentParser(
        description="Sync from cheminventory to datalab and back.",
    )
    subparsers = parser.add_subparsers(dest="command")

    sync_parser = subparsers.add_parser(
        "sync", help="Sync between cheminventory and datalab (default)."
    )
    for p in (parser, sync_parser):
        p.add_argument(
            "--dry-run",
            action="store_true",
            help="Do not create items in datalab.",
        )
        p.add_argument(
            "--skip-files",
            action="store_true",
            help="Do not download files from cheminventory.",
        )
        p.add_argument(
            "--c2d-only",
            action="store_true",
            help="Only sync from cheminventory to datalab.",
        )

    status_parser = subparsers.add_parser(
        "status",
        help="Print a summary of the connected cheminventory (no datalab connection required).",
    )

    env_inventory = os.getenv("CHEMINVENTORY_INVENTORY_ID")
    env_inventory_default = int(env_inventory) if env_inventory else None
    for p in (parser, sync_parser, status_parser):
        p.add_argument(
            "--log-level",
            type=str.upper,
            default=None,
            choices=("DEBUG", "INFO", "WARNING", "ERROR"),
            help="Verbosity of the logs. INFO reports every change made to either database; "
            "DEBUG additionally reports scanned items, file transfers and API calls. Defaults "
            f"to ${LOG_LEVEL_ENV_VAR} if set, otherwise {DEFAULT_LOG_LEVEL}.",
        )
        p.add_argument(
            "-v",
            "--verbose",
            action="store_true",
            help="Shorthand for --log-level DEBUG.",
        )
        p.add_argument(
            "--inventory",
            type=int,
            default=env_inventory_default,
            help="Numeric cheminventory inventory ID to operate on. Validated against "
            "the API key's accessible inventories. Defaults to the user's active "
            "inventory, or $CHEMINVENTORY_INVENTORY_ID if set.",
        )

    args = parser.parse_args()

    setup_logging("DEBUG" if args.verbose else args.log_level)

    if args.command == "status":
        _status(inventory_number=args.inventory)
        return

    syncer = ChemInventoryDatalabSyncer(
        dry_run=args.dry_run,
        skip_files=args.skip_files,
        c2d_only=args.c2d_only,
        inventory_number=args.inventory,
    )
    syncer.sync()


if __name__ == "__main__":
    _main()
