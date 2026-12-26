import datetime
import uuid

from random import choice

from sqlalchemy import Boolean, CheckConstraint, Column, DDL, ForeignKey, Index, Integer, JSON, DATE, String, DateTime, Text, TIMESTAMP, func, \
    Numeric, UniqueConstraint, UUID, event
from sqlalchemy.ext.declarative import declarative_base, declared_attr
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import relationship

DO_CDN = "https://assets.packstack.io"


class Base(object):
    @declared_attr
    def __tablename__(self):
        return self.__name__.lower()

    def update(self, kwargs):
        for key, value in kwargs.items():
            setattr(self, key, value)


Base = declarative_base(cls=Base)


# Free trip limit: trips created on/after this instant (naive UTC, matching
# Trip.created_at) count toward the limit even after they're deleted, so
# delete-and-recreate can't bypass it. Trips created before it count only while
# active, which grandfathers deletes made before the rule existed.
TRIP_LIMIT_LIFETIME_START = datetime.datetime(2026, 10, 7)


def trip_counts_toward_limit(trip):
    return (not trip.removed) or trip.created_at >= TRIP_LIMIT_LIFETIME_START


class User(Base):
    id = Column(Integer, primary_key=True, index=True)
    email = Column(String, unique=True, nullable=False, index=True)
    username = Column(String(15), unique=True, nullable=False, index=True)
    password = Column(String, nullable=True)
    google_id = Column(String, unique=True, index=True)
    apple_id = Column(String, unique=True, index=True)
    apple_refresh_token = Column(String, nullable=True)
    google_refresh_token = Column(String, nullable=True)
    email_verified = Column(Boolean, default=False)

    stripe_customer_id = Column(String)
    stripe_sub_id = Column(String)
    is_subscribed = Column(Boolean, default=False, nullable=False, server_default="false")

    # The purchase behind is_subscribed, copied from RevenueCat by the webhook
    # (and the workshop user_attribute_sync backfill). is_subscribed stays the
    # access flag; these describe it and feed Resend. All NULL until RevenueCat
    # reports a purchase. See utils/user_sync.py and
    # migrations/billing_attributes.sql.
    # active | cancelled | billing_issue | expired
    subscription_status = Column(String(20))
    # lifetime | annual | monthly | weekly | promotional | subscription
    subscription_plan = Column(String(20))
    subscription_product_id = Column(String(200))
    # RevenueCat store, lowercased: app_store | play_store | rc_billing | ...
    subscription_store = Column(String(20))
    # Renewal or end of the current period; NULL for lifetime.
    subscription_expires_at = Column(DateTime)
    # First purchase ("Pro since").
    subscription_started_at = Column(DateTime)
    subscription_synced_at = Column(DateTime)

    display_name = Column(String(50))
    bio = Column(String(500))
    unit_weight = Column(String(10), default="METRIC")
    unit_distance = Column(String(10), default="MI")
    unit_temperature = Column(String(10), default="F")
    currency = Column(String(10), default="USD")
    hide_table_headers = Column(Boolean, default=False)

    # Over-pack check (a trip packing more of an item than the user owns).
    # 'off' | 'warn' | 'block'. Enforced by clients only; the API never
    # rejects a pack write for it. See api/migrations/gear_quantity.sql.
    overpack_mode = Column(String(10), default="warn", nullable=False,
                           server_default="warn")
    overpack_include_consumables = Column(Boolean, default=True, nullable=False,
                                          server_default="true")

    # The visibility new trips start with (Trip.visibility). Copies of a trip
    # don't use it; they start unlisted. See migrations/trip_visibility.sql.
    default_trip_visibility = Column(String(10), nullable=False, default="unlisted",
                                     server_default="unlisted")

    # How often the username was changed, which is limited. Not derivable from
    # UsernameHistory: going back to an old name removes its row.
    username_changes = Column(Integer, nullable=False, default=0, server_default="0")

    # Social profiles
    instagram_url = Column(String(500))
    facebook_url = Column(String(500))
    youtube_url = Column(String(500))
    twitter_url = Column(String(500))
    snap_url = Column(String(500))
    personal_url = Column(String(500))

    # In case an account needs to be manually banned
    banned = Column(Boolean, default=False)

    # In case user deactivates their account
    deactivated = Column(Boolean, default=False)

    created_at = Column(
        DateTime, default=datetime.datetime.utcnow, nullable=False)
    updated_at = Column(TIMESTAMP, server_default=func.now())

    # Emails are unique ignoring case. See migrations/lowercase_emails.sql.
    __table_args__ = (
        Index("uq_user_email_lower", func.lower(email), unique=True),
        # Likewise usernames. See migrations/usernames.sql.
        Index("uq_user_username_lower", func.lower(username), unique=True),
        CheckConstraint("default_trip_visibility IN ('private', 'unlisted', 'public')",
                        name="ck_user_default_trip_visibility"),
    )

    # Relationships
    avatar = relationship("Image",
                          lazy="select",
                          primaryjoin="and_(User.id == Image.user_id, "
                          "Image.avatar == True)",
                          order_by="desc(Image.created_at)",
                          cascade="all, delete-orphan",
                          uselist=False)

    inventory = relationship("Item",
                             lazy="select",
                             primaryjoin="User.id == Item.user_id",
                             cascade="all, delete-orphan")

    trips = relationship("Trip",
                         backref="user",
                         lazy="select",
                         primaryjoin="User.id == Trip.user_id",
                         order_by="desc(Trip.end_date)",
                         cascade="all, delete-orphan")

    hiker_profiles = relationship("HikerProfile",
                                  lazy="select",
                                  primaryjoin="User.id == HikerProfile.user_id",
                                  cascade="all, delete-orphan")

    def to_dict(self):
        active_trips = sorted(
            [t for t in self.trips if not t.removed],
            key=lambda t: t.created_at,
            reverse=True,
        )
        return {
            "id": self.id,
            "username": self.username,
            "username_changes": self.username_changes,
            "default_trip_visibility": self.default_trip_visibility,
            "email": self.email,
            "display_name": self.display_name,
            "avatar": self.avatar,
            "bio": self.bio,
            "unit_weight": self.unit_weight,
            "unit_distance": self.unit_distance,
            "unit_temperature": self.unit_temperature,
            "currency": self.currency,
            "overpack_mode": self.overpack_mode,
            "overpack_include_consumables": self.overpack_include_consumables,
            "banned": self.banned,
            "deactivated": self.deactivated,
            "email_verified": self.email_verified,
            "is_subscribed": self.is_subscribed,

            "instagram_url": self.instagram_url,
            "youtube_url": self.youtube_url,
            "twitter_url": self.twitter_url,
            "facebook_url": self.facebook_url,
            "snap_url": self.snap_url,
            "personal_url": self.personal_url,

            "trips": active_trips,
            # What the free trip limit counts (includes recently deleted
            # trips); clients gate on this instead of len(trips).
            "trip_limit_count": sum(
                1 for t in self.trips if trip_counts_toward_limit(t)),
        }



class Item(Base):
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("user.id"))
    brand_id = Column(Integer, ForeignKey("brand.id"))
    product_id = Column(Integer, ForeignKey("product.id"))
    product_variant_id = Column(Integer, ForeignKey("productvariant.id"))
    category_id = Column(Integer, ForeignKey("itemcategory.id"))
    catalog_product_id = Column(Integer, ForeignKey("catalogproduct.id"))
    # True once the user has detached (or explicitly chosen) a catalog
    # product. Enrichment and the update path must not auto-link a
    # locked item.
    catalog_locked = Column(Boolean, default=False, nullable=False,
                            server_default="false")
    catalog_variant_id = Column(Integer, ForeignKey("catalogvariant.id"))
    sort_order = Column(Integer, default=0)
    removed = Column(Boolean, default=False)
    deleted = Column(Boolean, default=False)

    name = Column(String(100))
    weight = Column(Numeric)
    unit = Column(String(10))
    price = Column(Numeric)
    # How many of this item the user owns. Always >= 1. Multiplies closet
    # value, not closet weight; the per-pack carried count is PackItem.quantity.
    quantity = Column(Integer, default=1, nullable=False, server_default="1")
    calories = Column(Numeric, nullable=True)
    consumable = Column(Boolean, default=False)
    product_url = Column(String(1000))
    notes = Column(Text)
    # Free-form colorway as the user wants to see it ("Gemini Green",
    # "Black / Olive"). Purely aesthetic: never a catalog variant.
    color = Column(String(80))

    # Lifecycle: acquisition
    acquired_date = Column(DATE)
    acquisition_type = Column(String(20))
    purchase_retailer = Column(String(200))

    # Lifecycle: condition & status
    condition = Column(String(20))
    status = Column(String(20), default="active")

    # Lifecycle: retirement
    retired_date = Column(DATE)
    retired_reason = Column(String(50))
    replaced_by_id = Column(Integer, ForeignKey("item.id"))

    created_at = Column(
        DateTime, default=datetime.datetime.utcnow, nullable=False)
    updated_at = Column(TIMESTAMP, server_default=func.now())

    # Relationships
    brand = relationship("Brand", lazy="joined")
    product = relationship("Product", lazy="joined")
    product_variant = relationship("ProductVariant", lazy="joined")
    catalog_product = relationship("CatalogProduct", lazy="joined")
    catalog_variant = relationship("CatalogVariant", lazy="joined")
    category = relationship("ItemCategory",
                            lazy="joined",
                            foreign_keys=[category_id],
                            uselist=False)
    replaced_by = relationship("Item", remote_side="Item.id", uselist=False)


class Category(Base):
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("user.id"))
    name = Column(String(50))
    # Set on a user's own category that replaces a shared one (a rename of the
    # shared category, or a merge of it into this one). That shared category is
    # then no longer suggested to the user.
    forked_from_id = Column(Integer, ForeignKey("category.id"))

    # Names are unique case-insensitively among shared categories, and within
    # each user's own. See api/migrations/category_management.sql.
    __table_args__ = (
        Index("uq_category_shared_name", func.lower(name), unique=True,
              postgresql_where=user_id.is_(None)),
        Index("uq_category_user_name", user_id, func.lower(name), unique=True,
              postgresql_where=user_id.isnot(None)),
    )


class ItemCategory(Base):
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey('user.id'))
    category_id = Column(Integer, ForeignKey('category.id'))
    sort_order = Column(Integer, default=0)

    __table_args__ = (
        UniqueConstraint("user_id", "category_id", name="uq_itemcategory_user_category"),
    )

    category = relationship("Category", lazy="joined", uselist=False)


class Brand(Base):
    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(100), unique=True)
    removed = Column(Boolean, default=False)

    products = relationship("Product")


class Product(Base):
    id = Column(Integer, primary_key=True, index=True)
    brand_id = Column(Integer, ForeignKey("brand.id"))
    name = Column(String(250))
    removed = Column(Boolean, default=False)

    # Ensure product is unique per brand
    __table_args__ = (UniqueConstraint(
        'brand_id', 'name', name='_brand_product_uc'),)


class ProductVariant(Base):
    id = Column(Integer, primary_key=True, index=True)
    product_id = Column(Integer, ForeignKey("product.id"), nullable=False)
    name = Column(String(250), nullable=False)

    # Ensure variant is unique per product
    __table_args__ = (UniqueConstraint(
        'name', 'product_id', name='uc_name_product_id'),)


class CatalogProduct(Base):
    id = Column(Integer, primary_key=True, index=True)

    brand_name = Column(String(100), nullable=False, index=True)
    product_name = Column(String(250), nullable=False)
    # Normalized identity (models/keys.py); unique per product.
    brand_key = Column(String(100), nullable=False, index=True)
    product_key = Column(String(250), nullable=False)
    display_name = Column(String(500), nullable=False)

    weight = Column(Numeric)
    weight_unit = Column(String(10))
    product_url = Column(String(1000))
    description = Column(String(2000))
    image_url = Column(String(1000))
    category_suggestion = Column(String(100))
    subcategory = Column(String(100))
    catalog_url_slug = Column(String(500))
    additional_specs = Column(JSON)
    kcal = Column(Integer)

    brand_id = Column(Integer, ForeignKey("brand.id"))
    product_id = Column(Integer, ForeignKey("product.id"))   # legacy product this row was researched from

    status = Column(String(20), default="pending", index=True)
    source_item_count = Column(Integer)
    ai_confidence = Column(Numeric)

    created_at = Column(
        DateTime, default=datetime.datetime.utcnow, nullable=False)
    updated_at = Column(TIMESTAMP, server_default=func.now())

    __table_args__ = (
        UniqueConstraint('brand_key', 'product_key', name='uq_catalogproduct_keys'),
        Index('ix_catalog_search', 'status', 'brand_name', 'product_name'),
    )

    variants = relationship("CatalogVariant", back_populates="product",
                            order_by="CatalogVariant.sort_order")


class CatalogProductLegacyAlias(Base):
    """Legacy `Product` rows that resolve to a CatalogProduct other than the
    one researched from them: written when sibling catalog products are
    merged (Exos 38 / 48 / 58 -> Exos). `ensure_product` consults it before
    the FK and key lookups so a merged-away product is never re-created."""
    __tablename__ = "catalogproduct_legacy_alias"
    legacy_product_id = Column(Integer, ForeignKey("product.id"), primary_key=True)
    catalog_product_id = Column(Integer, ForeignKey("catalogproduct.id"), nullable=False, index=True)
    catalog_variant_id = Column(Integer, ForeignKey("catalogvariant.id"))   # the sibling's variant, if any
    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)


class CatalogVariant(Base):
    """A named option of a CatalogProduct. `weight IS NULL` means the
    variant is aesthetic (color, pattern) and does not affect weight; a
    non-null weight is the variant's own weight, overriding the product's
    base weight. See claude/catalog-variants-pivot.md."""
    id = Column(Integer, primary_key=True, index=True)
    catalog_product_id = Column(Integer, ForeignKey("catalogproduct.id"), nullable=False, index=True)

    name = Column(String(250), nullable=False)
    name_key = Column(String(250), nullable=False)   # canonical_variant_key(name)

    weight = Column(Numeric)          # null = aesthetic
    weight_unit = Column(String(10))
    kcal = Column(Integer)            # null = inherit product
    image_url = Column(String(1000))  # null = inherit product

    kind = Column(String(20))         # size|length|gender|color|capacity|other; AI-populated, optional
    aliases = Column(JSON)            # user spellings that resolved here
    sort_order = Column(Integer, default=0)
    hidden = Column(Boolean, default=False, nullable=False, server_default="false")

    created_at = Column(
        DateTime, default=datetime.datetime.utcnow, nullable=False)
    updated_at = Column(TIMESTAMP, server_default=func.now())

    product = relationship("CatalogProduct", back_populates="variants")

    __table_args__ = (
        UniqueConstraint('catalog_product_id', 'name_key', name='uq_catalogvariant_product_namekey'),
    )


class TrailEnrichment(Base):
    """Cached AI trail research, keyed by normalized location string.

    Trail specs (distance, elevation, terrain, pace, trail system) are
    properties of the trail, not the trip, so they're cached indefinitely.
    Temperatures vary by season and are cached per calendar month in
    monthly_temps: {"7": {"temp_min": 5, "temp_max": 18, "temp_category": "moderate"}}
    """
    id = Column(Integer, primary_key=True, index=True)

    location_key = Column(String(250), nullable=False, unique=True, index=True)
    canonical_location = Column(String(500), nullable=False)

    distance = Column(Numeric)              # km
    daily_elevation_gain = Column(Numeric)  # m
    terrain = Column(String(20))
    pace = Column(String(10))
    trail_system = Column(String(20))
    monthly_temps = Column(JSON)

    source = Column(String(20), default="ai")

    created_at = Column(
        DateTime, default=datetime.datetime.utcnow, nullable=False)
    updated_at = Column(TIMESTAMP, server_default=func.now())


class ItemLog(Base):
    id = Column(Integer, primary_key=True, index=True)
    item_id = Column(Integer, ForeignKey("item.id"), nullable=False)
    user_id = Column(Integer, ForeignKey("user.id"), nullable=False)
    event_type = Column(String(30), nullable=False)
    note = Column(Text)
    event_date = Column(DATE, nullable=False)

    old_condition = Column(String(20))
    new_condition = Column(String(20))
    old_weight = Column(Numeric)
    new_weight = Column(Numeric)
    cost = Column(Numeric)

    created_at = Column(
        DateTime, default=datetime.datetime.utcnow, nullable=False)

    __table_args__ = (
        Index('ix_itemlog_item_date', 'item_id', 'event_date'),
    )


class CategoryBenchmark(Base):
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("user.id"), nullable=False)
    category_name = Column(String(50), nullable=False)

    lifespan_years = Column(Numeric)
    expected_nights = Column(Numeric)
    expected_distance = Column(Numeric)
    distance_unit = Column(String(10))

    __table_args__ = (
        UniqueConstraint('user_id', 'category_name', name='uq_user_category_benchmark'),
    )


class Kit(Base):
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("user.id"), nullable=False)
    name = Column(String(200), nullable=False)

    created_at = Column(
        DateTime, default=datetime.datetime.utcnow, nullable=False)
    updated_at = Column(TIMESTAMP, server_default=func.now())

    items = relationship("KitItem", lazy="joined",
                         cascade="all, delete-orphan")


class KitItem(Base):
    kit_id = Column(Integer, ForeignKey("kit.id"), primary_key=True)
    item_id = Column(Integer, ForeignKey("item.id"), primary_key=True)
    quantity = Column(Numeric, default=1)

    item = relationship("Item",
                        lazy="joined",
                        foreign_keys=[item_id],
                        uselist=False)


class HikerProfile(Base):
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("user.id"), nullable=False)
    name = Column(String(255), nullable=False)
    weight = Column(Numeric, nullable=True)
    height = Column(Numeric, nullable=True)
    year_of_birth = Column(Integer, nullable=True)
    sex = Column(String(10), nullable=True)
    body_type = Column(String(20), nullable=True)
    is_default = Column(Boolean, default=False, nullable=False)

    created_at = Column(
        DateTime, default=datetime.datetime.utcnow, nullable=False)
    updated_at = Column(TIMESTAMP, server_default=func.now())


class PackItem(Base):
    pack_id = Column(Integer, ForeignKey("pack.id"), primary_key=True)
    item_id = Column(Integer, ForeignKey("item.id"), primary_key=True)
    quantity = Column(Numeric, default=1)
    # Kept equal to (worn_quantity > 0) by every API write; stored rather than
    # derived because pack items serialize straight from the row and older
    # clients read it.
    worn = Column(Boolean, default=False)
    # Units of this pack item that are worn, 0..quantity (e.g. 1 of 5 shirts).
    # See api/app/utils/pack_weight.py and migrations/worn_quantity.sql.
    worn_quantity = Column(Numeric, default=0, nullable=False, server_default="0")
    checked = Column(Boolean, default=False)
    sort_order = Column(Numeric, default=0)

    # Relationship
    item = relationship("Item",
                        lazy="joined",
                        foreign_keys=[item_id],
                        uselist=False)


class Post(Base):
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("user.id"), nullable=False)
    notes = Column(String(2500), nullable=False)
    removed = Column(Boolean, default=False)

    created_at = Column(
        DateTime, default=datetime.datetime.utcnow, nullable=False)
    updated_at = Column(TIMESTAMP, server_default=func.now())


class Pack(Base):
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("user.id"), nullable=False)
    trip_id = Column(Integer, ForeignKey("trip.id"))
    hiker_profile_id = Column(Integer, ForeignKey("hikerprofile.id"), nullable=True)
    title = Column(String(500), nullable=False)
    # Bumped by the database on every change to the pack's title/trip or to
    # any of its items, whichever code path made it (triggers below and in
    # migrations/pack_version.sql). PUT /pack/{id} refuses a save made against
    # an older version, so a stale client copy can't overwrite newer items.
    # Never written by the ORM.
    version = Column(Integer, nullable=False, server_default="0")

    # Relationships
    items = relationship("PackItem", lazy="joined",
                         cascade="all, delete-orphan")


class PackSnapshot(Base):
    """A pack's items as they were just before a PUT that removed some.

    Recovery net for items lost to an overwrite: nothing reads it
    automatically. No foreign key, so it outlives the pack.
    """
    id = Column(Integer, primary_key=True)
    pack_id = Column(Integer, nullable=False, index=True)
    user_id = Column(Integer, nullable=False)
    version = Column(Integer, nullable=False)
    title = Column(String(500))
    items = Column(JSON, nullable=False)
    removed_item_ids = Column(JSON, nullable=False)
    # False when the save came from a client too old to send `version` --
    # the saves that can't be checked for staleness.
    versioned = Column(Boolean, nullable=False)
    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)


# Keep in step with migrations/pack_version.sql, which installs the same on
# existing databases; these run only when create_all creates the tables.
event.listen(Pack.__table__, "after_create", DDL("""
CREATE OR REPLACE FUNCTION pack_bump_version() RETURNS trigger AS $$
BEGIN
  IF (NEW.title, NEW.trip_id) IS DISTINCT FROM (OLD.title, OLD.trip_id) THEN
    NEW.version := OLD.version + 1;
  END IF;
  RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER pack_bump_version BEFORE UPDATE ON pack
FOR EACH ROW EXECUTE FUNCTION pack_bump_version();
""").execute_if(dialect="postgresql"))

event.listen(PackItem.__table__, "after_create", DDL("""
CREATE OR REPLACE FUNCTION packitem_bump_pack_version() RETURNS trigger AS $$
BEGIN
  IF TG_OP <> 'INSERT' THEN
    UPDATE pack SET version = version + 1 WHERE id = OLD.pack_id;
  END IF;
  IF TG_OP = 'INSERT' OR NEW.pack_id IS DISTINCT FROM OLD.pack_id THEN
    UPDATE pack SET version = version + 1 WHERE id = NEW.pack_id;
  END IF;
  RETURN NULL;
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER packitem_bump_pack_version AFTER INSERT OR UPDATE OR DELETE ON packitem
FOR EACH ROW EXECUTE FUNCTION packitem_bump_pack_version();
""").execute_if(dialect="postgresql"))


class Trip(Base):
    id = Column(Integer, primary_key=True, index=True)
    uuid = Column(UUID(as_uuid=True), default=uuid.uuid4)
    user_id = Column(Integer, ForeignKey("user.id"), nullable=False)

    title = Column(String(500), nullable=False)
    location = Column(String(500))
    start_date = Column(DATE)
    end_date = Column(DATE)

    temp_min = Column(Integer)
    temp_max = Column(Integer)
    temp_category = Column(String(10))
    distance = Column(Numeric)
    daily_elevation_gain = Column(Numeric)
    terrain = Column(String(20))
    pace = Column(String(10))
    notes = Column(String(2500))
    trail_system = Column(String(20))
    enrich_status = Column(String(20))
    # private: owner only | unlisted: anyone with the uuid link |
    # public: unlisted, and may be listed on the owner's public profile.
    # New trips get the owner's default_trip_visibility; after that it changes
    # through PUT /trip/{id}/visibility only.
    visibility = Column(String(10), nullable=False, default="unlisted",
                        server_default="unlisted")
    # Retired, replaced by visibility. Never written; still in the owner's trip
    # responses because released mobile builds have it in their types.
    published = Column(Boolean, default=False)
    removed = Column(Boolean, default=False)

    created_at = Column(
        DateTime, default=datetime.datetime.utcnow, nullable=False)
    updated_at = Column(TIMESTAMP, server_default=func.now())

    # See migrations/trip_visibility.sql.
    __table_args__ = (
        CheckConstraint("visibility IN ('private', 'unlisted', 'public')",
                        name="ck_trip_visibility"),
        Index("uq_trip_uuid", "uuid", unique=True),
    )


class Condition(Base):
    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, nullable=False)


class Geography(Base):
    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, nullable=False)


class Image(Base):
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("user.id"), nullable=False)
    avatar = Column(Boolean, default=False)
    sort_order = Column(Integer, default=0)
    caption = Column(String(500))

    trip_id = Column(Integer, ForeignKey("trip.id"))
    item_id = Column(Integer, ForeignKey("item.id"))
    post_id = Column(Integer, ForeignKey("post.id"))

    s3_key = Column(String)
    s3_key_thumb = Column(String)
    s3_url = Column(String)
    s3_url_thumb = Column(String)

    created_at = Column(
        DateTime, default=datetime.datetime.utcnow, nullable=False)

    @hybrid_property
    def s3(self):
        return self.s3_key

    # Defines the asset url
    @s3.setter
    def s3(self, metadata):
        entity = metadata['entity']  # trip, image, post or avatar
        extension = '.png'

        # entity path segment
        entity_id = self.trip_id or self.item_id or self.post_id
        entity_path = ''
        if entity_id:
            entity_path = f'/{entity_id}'

        full_filename = f'{self.id}{extension}'
        thumb_filename = f'{self.id}-thumb{extension}'

        s3_key_path = f'user/{self.user_id}/{entity}{entity_path}'
        s3_key = f'{s3_key_path}/{full_filename}'
        s3_key_thumb = f'{s3_key_path}/{thumb_filename}'

        self.s3_key = s3_key
        self.s3_key_thumb = s3_key_thumb
        self.s3_url = f'{DO_CDN}/{s3_key}'
        self.s3_url_thumb = f'{DO_CDN}/{s3_key_thumb}'


class TripCondition(Base):
    trip_id = Column(Integer, ForeignKey("trip.id"), primary_key=True)
    condition_id = Column(Integer, ForeignKey(
        "condition.id"), primary_key=True)


class TripGeography(Base):
    trip_id = Column(Integer, ForeignKey("trip.id"), primary_key=True)
    geography_id = Column(Integer, ForeignKey(
        "geography.id"), primary_key=True)


class Comment(Base):
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("user.id"), nullable=False)
    post_id = Column(Integer, ForeignKey("post.id"))
    trip_id = Column(Integer, ForeignKey("trip.id"))
    comment = Column(String(1000), nullable=False)
    removed = Column(Boolean, default=False)

    created_at = Column(
        DateTime, default=datetime.datetime.utcnow, nullable=False)
    updated_at = Column(TIMESTAMP, server_default=func.now())


class Follow(Base):
    user_id = Column(Integer, ForeignKey("user.id"), primary_key=True)
    following_id = Column(Integer, ForeignKey("user.id"), primary_key=True)


class LikePost(Base):
    user_id = Column(Integer, ForeignKey("user.id"), primary_key=True)
    post_id = Column(Integer, ForeignKey("post.id"), primary_key=True)


class LikeTrip(Base):
    user_id = Column(Integer, ForeignKey("user.id"), primary_key=True)
    trip_id = Column(Integer, ForeignKey("trip.id"), primary_key=True)


class LikeComment(Base):
    user_id = Column(Integer, ForeignKey("user.id"), primary_key=True)
    comment_id = Column(Integer, ForeignKey("comment.id"), primary_key=True)


class LikeImage(Base):
    user_id = Column(Integer, ForeignKey("user.id"), primary_key=True)
    image_id = Column(Integer, ForeignKey("image.id"), primary_key=True)


class Reported(Base):
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("user.id"), primary_key=True)
    post_id = Column(Integer, ForeignKey("post.id"))
    trip_id = Column(Integer, ForeignKey("trip.id"))

    created_at = Column(
        DateTime, default=datetime.datetime.utcnow, nullable=False)


class EmailVerification(Base):
    id = Column(Integer, primary_key=True, index=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey("user.id"))
    callback_id = Column(String)
    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)

    def __init__(self, user_id):
        self.callback_id = self.generate_callback_id()
        self.user_id = user_id

    @staticmethod
    def generate_callback_id():
        return ''.join(choice('0123456789ABCDEF') for i in range(16))


class AuthOtp(Base):
    id = Column(Integer, primary_key=True, index=True, autoincrement=True)
    email = Column(String, nullable=False, index=True)
    otp_code = Column(String(6), nullable=False)
    username = Column(String(15), nullable=True)
    is_registration = Column(Boolean, default=False, nullable=False)
    expires_at = Column(DateTime, nullable=False)
    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)


class UsernameHistory(Base):
    """A username its owner has given up. Reserved for them, so links to the
    old name can redirect and nobody else can take it over.
    See api/migrations/usernames.sql."""
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("user.id"), nullable=False, index=True)
    username = Column(String(15), nullable=False)
    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)

    __table_args__ = (
        Index("uq_usernamehistory_username_lower", func.lower(username), unique=True),
    )


class UserAttribution(Base):
    """The ad click / UTM-tagged visit that brought a user in, saved at
    registration (first touch, one row per user). Feeds the Google Ads
    conversion uploads in utils/ad_conversions.py.
    See api/migrations/ad_attribution.sql."""
    user_id = Column(Integer, ForeignKey("user.id"), primary_key=True)
    gclid = Column(String(255))
    gbraid = Column(String(255))
    wbraid = Column(String(255))
    utm_source = Column(String(255))
    utm_medium = Column(String(255))
    utm_campaign = Column(String(255))
    utm_content = Column(String(255))
    utm_term = Column(String(255))
    landing_path = Column(String(255))
    # When the visitor landed from the ad (naive UTC). Google only accepts a
    # conversion within the click window after this.
    clicked_at = Column(DateTime)
    # "granted" when the visitor accepted ad measurement on the consent banner
    # (shown in the EEA, UK and Switzerland); null everywhere else. Sent to
    # Google with each conversion.
    ad_consent = Column(String(20))
    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)


class AdConversion(Base):
    """A conversion reported (or to be reported) to an ad platform. One row per
    (kind, transaction_id); the transaction id is also what Google dedupes on,
    so a re-send can never double count."""
    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey("user.id"), nullable=False, index=True)
    kind = Column(String(20), nullable=False)            # sign_up | purchase
    transaction_id = Column(String(255), nullable=False)
    value = Column(Numeric)                              # USD; NULL for sign-ups
    currency = Column(String(3))
    event_at = Column(DateTime, nullable=False)          # naive UTC
    # pending | sent | failed | skipped
    status = Column(String(20), nullable=False, default="pending", server_default="pending")
    attempts = Column(Integer, nullable=False, default=0, server_default="0")
    last_error = Column(Text)
    sent_at = Column(DateTime)
    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)

    __table_args__ = (
        UniqueConstraint("kind", "transaction_id", name="uq_adconversion_kind_txn"),
    )
