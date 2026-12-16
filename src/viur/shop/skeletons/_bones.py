import time
import typing as t
from itertools import chain

from viur.core import db
from viur.core.bones import RelationalBone, RelationalUpdateLevel
from viur.core.skeleton import SkeletonInstance

from ..globals import SHOP_LOGGER

logger = SHOP_LOGGER.getChild(__name__)


class SnapshotRelationalBone(RelationalBone):
    """A :class:`RelationalBone` that keeps its cached ``refKeys`` copy in sync
    while the owning skeleton is still editable, and freezes that copy once the
    owning skeleton is frozen.

    Background
    ----------
    viur-core only offers a *static* :class:`RelationalUpdateLevel`, and neither
    value fits an order/cart address:

    - ``Always`` keeps the cached copy in sync with the referenced entity, but a
      completed (frozen) order would then change retroactively whenever the
      referenced address gets edited later.
    - ``OnValueAssignment`` freezes the copy at assignment time, but then never
      reflects edits made to the referenced entity during an ongoing checkout
      (e.g. the customer adds a birthdate in a later step or corrects the
      address) -- the stale copy is what gets persisted with the order.

    This bone combines both: it is configured with ``updateLevel=Always`` so the
    copy is kept in sync -- both by the ``update_relations`` task (triggered when
    the referenced entity changes) and by explicit :meth:`refresh` calls -- as
    long as the owning skeleton is *not* frozen, and turns :meth:`refresh` into a
    no-op once it *is* frozen, preserving the snapshot captured at freeze time.

    :param is_frozen: Callable deciding whether the owning skeleton is frozen and
        its snapshot must be preserved. Defaults to reading the boolean
        ``is_frozen`` bone.
    """

    def __init__(
        self,
        *args: t.Any,
        is_frozen: t.Callable[[SkeletonInstance], bool] = lambda skel: bool(skel["is_frozen"]),
        updateLevel: RelationalUpdateLevel = RelationalUpdateLevel.Always,
        **kwargs: t.Any,
    ) -> None:
        # The live-sync behaviour relies on updateLevel=Always
        if updateLevel != RelationalUpdateLevel.Always:
            raise ValueError(f"{type(self).__name__} only accepts RelationalUpdateLevel.Always")
        super().__init__(updateLevel=updateLevel, *args, **kwargs)
        self.is_frozen = is_frozen

    def refresh(self, skel: SkeletonInstance, name: str) -> None:
        """Refresh the cached copy -- unless the owning skeleton is frozen, in
        which case the snapshot captured at freeze time is preserved."""
        if self.is_frozen(skel):
            logger.debug(f"Skipping refresh of frozen {name!r} on {skel['key']!r}")
            return
        super().refresh(skel, name)

    def postSavedHandler(self, skel: SkeletonInstance, boneName: str, key: db.Key) -> None:
        """Write the ``viur-relations`` entries like :class:`RelationalBone`, but
        with ``OnValueAssignment`` instead of ``Always`` once the owning skeleton
        is frozen.

        viur-core stores the bone's static ``updateLevel`` in every entry, and its
        ``update_relations`` task patches each source entity whose entry is
        ``Always`` whenever the referenced entity is written (``changedate`` changes
        on every write and is part of ``refKeys={"*"}``). For a frozen skeleton
        :meth:`refresh` is a no-op, so that patch would rewrite it unchanged - for
        every order that ever used an address, on every write of that address.
        ``update_relations`` does not query ``OnValueAssignment`` entries.

        Entries written before this change are switched on the next write of their
        frozen skeleton, at the latest by the next ``update_relations`` run that
        patches it.

        Copy of ``RelationalBone.postSavedHandler`` (viur-core 3.9.7, identical
        since 3.8.41 except for the corrupt-entry ``except``); only the update
        level differs. Replace it by a viur-core hook once one exists.
        """
        update_level = RelationalUpdateLevel.OnValueAssignment if self.is_frozen(skel) else self.updateLevel

        viur_src_kind = key.kind
        viur_src_property = boneName

        # Hack for RelationalBones in containers (like RecordBones)
        if "." in boneName:
            _, boneName = boneName.rsplit(".", 1)  # bone name to fummel out of the skeleton (again...)

        if not skel[boneName]:
            values = []
        elif self.multiple and self.languages:
            values = chain(*skel[boneName].values())
        elif self.languages:
            values = list(skel[boneName].values())
        elif self.multiple:
            values = skel[boneName]
        else:
            values = [skel[boneName]]

        # Keep a set of all referenced keys
        values = [value for value in values if value]
        values_keys = {value["dest"]["key"] for value in values}

        # Referenced parent values
        src_values = db.Entity(key)
        if skel.dbEntity:
            src_values |= {bone: skel.dbEntity.get(bone) for bone in self.parentKeys or ()}

        # Now is now, nana nananaaaaaaa...
        now = time.time()

        # All relation entities share the source entity's group (parent=key), so they are
        # collected here and written in one commit instead of one put per relation: that is a
        # single round-trip, and a single write against the one-write-per-second-and-entity-group
        # rate limit rather than one per relation.
        to_put: list[db.Entity] = []
        to_delete: list[db.Key] = []

        # Helper function to fill a relation entity from a bone value
        def __update_relation(entity: db.Entity, data: dict):
            ref_skel = data["dest"]
            rel_skel = data["rel"]

            entity["dest"] = ref_skel.serialize(parentIndexed=True)
            entity["rel"] = rel_skel.serialize(parentIndexed=True) if rel_skel else None
            entity["src"] = src_values

            entity["viur_src_kind"] = viur_src_kind
            entity["viur_src_property"] = viur_src_property
            entity["viur_dest_kind"] = self.kind
            entity["viur_delayed_update_tag"] = now
            entity["viur_relational_updateLevel"] = update_level.value  # the only change to viur-core
            entity["viur_relational_consistency"] = self.consistency.value
            # Store expanded bone names, not raw refKeys patterns.
            # refKeys may contain fnmatch wildcards (e.g. "delivery_time_*" matching
            # "delivery_time_min", "delivery_time_max", "delivery_time_range").
            # update_relations filters viur-relations via Datastore IN-query with the
            # literal changed bone name - wildcard patterns would never match there.
            entity["viur_foreign_keys"] = list(self._ref_keys)
            entity["viurTags"] = skel.dbEntity.get("viurTags") if skel.dbEntity else None

            to_put.append(entity)

        # Query and update existing entries pointing to this bone
        query = db.Query("viur-relations") \
            .filter("viur_src_kind =", viur_src_kind) \
            .filter("viur_dest_kind =", self.kind) \
            .filter("viur_src_property =", viur_src_property) \
            .filter("src.__key__ =", key)

        for entity in query.iter():
            try:
                if entity["dest"].key not in values_keys:  # Relation has been removed
                    to_delete.append(entity.key)
                    continue

            except (KeyError, AttributeError):  # This entry is corrupt (missing or empty dest)
                to_delete.append(entity.key)

            else:  # Relation: Updated
                # Find the newest item matching this key (this has to been done this way)...
                value = [value for value in values if value["dest"]["key"] == entity["dest"].key][0]
                # ... and remove it from the list of values
                values.remove(value)
                values_keys.remove(value["dest"]["key"])

                # Update existing database entry
                __update_relation(entity, value)

        # Add new database entries for the remaining values
        for value in values:
            __update_relation(db.Entity(db.Key("viur-relations", parent=key)), value)

        # A key is either deleted or written, never both, so the order of the two is irrelevant
        if to_delete:
            db.delete(to_delete)

        if to_put:
            db.put(to_put)

        # Call postSavedHandler on UsingSkel (RelSkel)
        if self.using:
            for idx, lang, value in self.iter_bone_value(skel, boneName):
                if not value or not value["rel"]:
                    continue
                for bone_name, bone in value["rel"].items():
                    bone.postSavedHandler(value["rel"], bone_name, key)
