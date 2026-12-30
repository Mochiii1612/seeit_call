"""Industry templates (AI Employee 2.0, phase 4, 30 Dec 2026): what each kind of business is suggested to record about
what it offers, how it may sort its knowledge, and which jobs suit it.

    t = template("education")        # Template(offer_label="Courses", fields=(Field("duration", ...), ...), ...)
    topics_for("health")             # the fact topics a clinic picks from: the common ones plus "Doctors", ...

A template only suggests: a business takes its industry's fields as its own (workspaces.offer_fields) and then
renames, adds or removes them freely (dashboard/business.py). There is one data model for every industry: an
offering (migrations/0077) is a name, a category, a description and the business's own details, whether it is a
course, a solar system, a property, a department or a job role. Nothing here is a separate implementation per
industry.
"""

from __future__ import annotations

from dataclasses import dataclass

from dashboard import catalogue, knowledge_health


@dataclass(frozen=True)
class Field:
    key: str
    label: str
    price: bool = False  # a price: left out of calls for an employee that never says one (voice_agent/prices.py)


@dataclass(frozen=True)
class Template:
    offer_label: str  # what the business calls what it offers: "Courses"
    offer_one: str  # one of them: "course"
    fields: tuple[Field, ...]
    categories: tuple[str, ...] = ()  # examples for an offering's category
    topics: tuple[tuple[str, str], ...] = ()  # knowledge topics of its own, after the common ones
    about: str = ""  # an example for the profile's About box


GENERAL = Template("Products and services", "product or service",
                   (Field("details", "Details"), Field("availability", "Availability"), Field("price", "Price", True)),
                   about="What you do, for whom, and what makes you different, in a few lines.")

TEMPLATES: dict[str, Template] = {
    "education": Template(
        "Courses", "course",
        (Field("duration", "Duration"), Field("mode", "Online or in class"), Field("eligibility", "Who can join"),
         Field("next_batch", "Next batch"), Field("fee", "Fee", True)),
        ("Full-time", "Weekend", "Crash course"),
        (("eligibility", "Eligibility"), ("admissions", "Admissions"), ("placements", "Placements")),
        "A coaching centre in Kukatpally for Class 8-12 maths and science, with small batches and weekly tests."),
    "solar": Template(
        "Solar systems", "solar system",
        (Field("capacity", "Capacity (kW)"), Field("panels", "Panels and inverter"), Field("subsidy", "Subsidy"),
         Field("warranty", "Warranty"), Field("price", "Price", True)),
        ("Home rooftop", "Commercial", "Off-grid"),
        (("subsidy", "Subsidy"), ("warranty", "Warranty"), ("installation", "Installation")),
        "Rooftop solar for homes and shops in Hyderabad: survey, subsidy paperwork, installation and service."),
    "real_estate": Template(
        "Properties", "property",
        (Field("location", "Location"), Field("type", "Type"), Field("size", "Size"),
         Field("status", "Ready or under construction"), Field("approvals", "Approvals"), Field("price", "Price", True)),
        ("Plots", "Flats", "Villas", "Commercial"),
        (("approvals", "Approvals"), ("loans", "Home loans"), ("site_visits", "Site visits")),
        "Plotted layouts and gated villa projects on the Hyderabad-Vijayawada highway."),
    "health": Template(
        "Departments and services", "department or service",
        (Field("doctors", "Doctors"), Field("timings", "Timings"), Field("days", "Days"),
         Field("fee", "Consultation fee", True)),
        ("Consultation", "Tests and scans", "Procedures"),
        (("doctors", "Doctors"), ("insurance", "Insurance"), ("appointments", "Appointments")),
        "A family clinic with general medicine, children's and women's health, and an in-house lab."),
    "recruitment": Template(
        "Job roles", "job role",
        (Field("location", "Location"), Field("experience", "Experience"), Field("qualification", "Qualification"),
         Field("openings", "Openings"), Field("salary", "Salary", True)),
        ("IT", "Sales", "Operations", "Healthcare"),
        (("eligibility", "Eligibility"), ("interviews", "Interviews"), ("documents", "Documents")),
        "We place freshers and experienced staff with companies in Hyderabad and Bengaluru."),
    "food": Template(
        "Rooms and menu", "room or dish",
        (Field("details", "Details"), Field("timings", "Timings"), Field("capacity", "Serves or sleeps"),
         Field("price", "Price", True)),
        ("Rooms", "Banquet", "Menu"),
        (("bookings", "Bookings"), ("menu", "Menu")),
        "A family restaurant and 24-room hotel near the bus stand, with a banquet hall for 200."),
    "vehicles": Template(
        "Models", "model",
        (Field("variants", "Variants"), Field("fuel", "Fuel"), Field("mileage", "Mileage"),
         Field("availability", "Availability"), Field("price", "Price", True)),
        ("Cars", "Bikes", "Scooters", "EV"),
        (("finance", "Finance and EMI"), ("service", "Service"), ("test_drives", "Test drives")),
        "An authorised two-wheeler showroom and service centre."),
    "retail": Template(
        "Collections", "collection",
        (Field("material", "Material"), Field("range", "Range"), Field("sizes", "Sizes"),
         Field("price", "Price", True)),
        ("Gold", "Silver", "Sarees", "Kids"),
        (("offers", "Offers"), ("exchange", "Exchange and returns")),
        "A family jewellery store since 1985, with gold, silver and diamond collections."),
    "services": Template(
        "Services", "service",
        (Field("for_whom", "For whom"), Field("documents", "Documents needed"), Field("timeline", "Timeline"),
         Field("fee", "Fee", True)),
        ("Tax", "Registration", "Legal", "Audit"),
        (("documents", "Documents"), ("appointments", "Appointments")),
        "A chartered accountants' firm for GST, income tax and company registration."),
    "building": Template(
        "Services", "service",
        (Field("includes", "What's included"), Field("timeline", "Timeline"), Field("materials", "Materials"),
         Field("price", "Price", True)),
        ("Kitchens", "Wardrobes", "Full home", "Painting"),
        (("site_visits", "Site visits"), ("warranty", "Warranty")),
        "Modular kitchens and full-home interiors, with a free measurement visit."),
    "local": Template(
        "Services", "service",
        (Field("duration", "Duration"), Field("timings", "Timings"), Field("price", "Price", True)),
        ("Hair", "Skin", "Fitness", "Repairs"),
        (("bookings", "Bookings"),),
        "A unisex salon open seven days a week."),
    "travel": Template(
        "Packages", "package",
        (Field("destinations", "Destinations"), Field("duration", "Duration"), Field("dates", "Dates"),
         Field("includes", "What's included"), Field("price", "Price", True)),
        ("Pilgrimage", "Family", "Honeymoon", "Abroad"),
        (("visas", "Visas"), ("bookings", "Bookings")),
        "Pilgrimage and family tour packages from Hyderabad."),
    "finance": Template(
        "Products", "product",
        (Field("eligibility", "Eligibility"), Field("documents", "Documents needed"), Field("tenure", "Tenure"),
         Field("rate", "Interest rate", True)),
        ("Home loan", "Personal loan", "Insurance"),
        (("eligibility", "Eligibility"), ("documents", "Documents")),
        "Home, personal and gold loans from leading banks, with free eligibility checks."),
}

LIMITS = {"label": 40, "field": 30, "fields": 10, "name": 120, "category": 60, "description": 600, "value": 200,
          "about": 600, "locations": 300, "hours": 200, "phone": 40, "email": 120, "website": 200, "speaking": 300}


def template(industry: str) -> Template:
    """The industry's template; the general one for "other", "" or an industry without one."""
    return TEMPLATES.get(industry, GENERAL)


def suggested_fields(industry: str) -> list[dict]:
    """The industry's fields as a business keeps them (workspaces.offer_fields)."""
    return [{"key": f.key, "label": f.label, "price": f.price} for f in template(industry).fields]


def topics_for(industry: str) -> dict[str, str]:
    """The fact topics a business of this industry picks from: the common ones, its own, then Other."""
    common = {k: v for k, v in knowledge_health.TOPICS.items() if k != "other"}
    own = {k: v for k, v in template(industry).topics if k not in common}
    return {**common, **own, "other": knowledge_health.TOPICS["other"]}


def industry_name(key: str) -> str:
    i = catalogue.industry(key)
    return i.name if i else ""


# Every topic any industry offers: a fact's topic is kept if it is one of these (dashboard/employees.py save_facts).
ALL_TOPICS: dict[str, str] = {**knowledge_health.TOPICS,
                              **{k: v for t in TEMPLATES.values() for k, v in t.topics}}
