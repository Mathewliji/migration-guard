class User(Base):
    __tablename__ = "users"
    id = Column(Integer, primary_key=True)
    legacy_phone = Column(String)

def format_contact(user):
    return f"{user.full_name} <{user.legacy_phone}>"
