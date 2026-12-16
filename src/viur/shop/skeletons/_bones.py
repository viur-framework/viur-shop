import typing as t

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
        """Write the relation entries like any :class:`RelationalBone`, and take
        them out of ``update_relations`` once the owning skeleton is frozen.

        viur-core stores the bone's static ``updateLevel`` in every
        ``viur-relations`` entry. Its ``update_relations`` task patches each source
        entity whose entry is ``Always`` whenever the referenced entity is written
        (``changedate`` changes on every write and is part of ``refKeys={"*"}``).
        For a frozen skeleton :meth:`refresh` is a no-op, so that patch rewrites
        the frozen skeleton unchanged -- for every order that ever used an
        address, on every write of that address.

        Once frozen, the entries are therefore downgraded to
        ``OnValueAssignment``, which ``update_relations`` does not query. Entries
        written before this change are downgraded on the next write of their
        frozen skeleton -- at the latest by the next ``update_relations`` run that
        patches it.
        """
        super().postSavedHandler(skel, boneName, key)

        if not self.is_frozen(skel):
            return

        # Same query viur-core uses to find the entries it has just written
        query = db.Query("viur-relations") \
            .filter("viur_src_kind =", key.kind) \
            .filter("viur_dest_kind =", self.kind) \
            .filter("viur_src_property =", boneName) \
            .filter("src.__key__ =", key)

        to_put = []
        for entity in query.iter():
            if entity.get("viur_relational_updateLevel") == RelationalUpdateLevel.Always.value:
                entity["viur_relational_updateLevel"] = RelationalUpdateLevel.OnValueAssignment.value
                to_put.append(entity)

        if to_put:
            db.put(to_put)
