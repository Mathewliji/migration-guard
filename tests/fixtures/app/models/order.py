class Order(Base):
    __tablename__ = "orders"
    customer_ref = Column(String)
