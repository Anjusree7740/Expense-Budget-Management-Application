from datetime import datetime, date, timedelta
from enum import Enum
from typing import Optional, List, Dict

from fastapi import FastAPI, HTTPException, Depends, Query
from pydantic import BaseModel, Field, validator
from sqlalchemy import (
    Column, Integer, String, Float, DateTime, Enum as SAEnum,
    ForeignKey, create_engine, func
)
from sqlalchemy.orm import declarative_base, sessionmaker, relationship, Session

DATABASE_URL = "sqlite:///./expenses.db"
engine = create_engine(DATABASE_URL, connect_args={"check_same_thread": False})
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()

class CategoryEnum(str, Enum):
    Food = "Food"
    Transport = "Transport"
    Entertainment = "Entertainment"
    Utilities = "Utilities"
    Other = "Other"

class User(Base):
    __tablename__ = "users"
    user_id = Column(Integer, primary_key=True, index=True)
    username = Column(String, unique=True, nullable=False, index=True)
    salary = Column(Float, default=0.0)

    expenses = relationship("Expense", back_populates="user", cascade="all, delete-orphan")

class Expense(Base):
    __tablename__ = "expenses"
    expense_id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.user_id"), nullable=False, index=True)
    name = Column(String, nullable=False)
    amount = Column(Float, nullable=False)
    category = Column(SAEnum(CategoryEnum), nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)

    user = relationship("User", back_populates="expenses")

Base.metadata.create_all(bind=engine)

class UserCreate(BaseModel):
    username: str = Field(..., min_length=1)
    salary: Optional[float] = 0.0

class UserRead(BaseModel):
    user_id: int
    username: str
    salary: float
    class Config:
        orm_mode = True

class ExpenseCreate(BaseModel):
    user_id: int
    name: str = Field(..., min_length=1)
    amount: float
    category: CategoryEnum

    @validator("amount")
    def amount_positive(cls, v):
        if v <= 0:
            raise ValueError("amount must be > 0")
        return v

class ExpenseRead(BaseModel):
    expense_id: int
    user_id: int
    name: str
    amount: float
    category: CategoryEnum
    created_at: datetime
    class Config:
        orm_mode = True

class TotalsRead(BaseModel):
    total_expense: float
    total_salary: float
    remaining_amount: float
    category_breakdown: Dict[CategoryEnum, float]

app = FastAPI(title="Expense & Budget Management API")

def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

def get_user_or_404(db: Session, user_id: int) -> User:
    user = db.query(User).filter(User.user_id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail=f"User {user_id} not found")
    return user

@app.post("/users/", response_model=UserRead)
def create_user(user_in: UserCreate, db: Session = Depends(get_db)):
    existing = db.query(User).filter(func.lower(User.username) == user_in.username.lower()).first()
    if existing:
        raise HTTPException(status_code=400, detail="username already exists")
    user = User(username=user_in.username, salary=user_in.salary or 0.0)
    db.add(user)
    db.commit()
    db.refresh(user)
    return user

@app.post("/expenses/", response_model=ExpenseRead)
def create_expense(exp_in: ExpenseCreate, db: Session = Depends(get_db)):
    user = db.query(User).filter(User.user_id == exp_in.user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail=f"User {exp_in.user_id} not found")
    expense = Expense(
        user_id=exp_in.user_id,
        name=exp_in.name,
        amount=exp_in.amount,
        category=exp_in.category,
    )
    db.add(expense)
    db.commit()
    db.refresh(expense)
    return expense

@app.get("/expenses/{user_id}", response_model=List[ExpenseRead])
def list_expenses(
    user_id: int,
    day: Optional[str] = Query(None, description="YYYY-MM-DD"),
    week: Optional[int] = Query(None, ge=1, le=53),
    month: Optional[int] = Query(None, ge=1, le=12),
    year: Optional[int] = Query(None, description="Used with week or month (YYYY)"),
    category: Optional[CategoryEnum] = None,
    db: Session = Depends(get_db),
):
    user = get_user_or_404(db, user_id)
    q = db.query(Expense).filter(Expense.user_id == user_id)

    if day:
        try:
            d = datetime.strptime(day, "%Y-%m-%d").date()
        except ValueError:
            raise HTTPException(status_code=400, detail="day must be YYYY-MM-DD")
        start = datetime.combine(d, datetime.min.time())
        end = datetime.combine(d, datetime.max.time())
        q = q.filter(Expense.created_at >= start, Expense.created_at <= end)

    if week is not None:
        if year is None:
            raise HTTPException(status_code=400, detail="year is required when filtering by week")
        week_start_date = date.fromisocalendar(year, week, 1)
        start = datetime.combine(week_start_date, datetime.min.time())
        end = datetime.combine(week_start_date + timedelta(days=6), datetime.max.time())
        q = q.filter(Expense.created_at >= start, Expense.created_at <= end)

    if month is not None:
        if year is None:
            raise HTTPException(status_code=400, detail="year is required when filtering by month")
        start = datetime(year, month, 1)
        next_month = datetime(year + 1, 1, 1) if month == 12 else datetime(year, month + 1, 1)
        end = next_month - timedelta(seconds=1)
        q = q.filter(Expense.created_at >= start, Expense.created_at <= end)

    if category is not None:
        q = q.filter(Expense.category == category)

    expenses = q.order_by(Expense.created_at.desc()).all()
    return expenses

@app.get("/totals/{user_id}", response_model=TotalsRead)
def totals(user_id: int, db: Session = Depends(get_db)):
    user = get_user_or_404(db, user_id)
    total_expense = db.query(func.coalesce(func.sum(Expense.amount), 0.0)).filter(Expense.user_id == user_id).scalar()
    total_salary = float(user.salary or 0.0)
    remaining = total_salary - float(total_expense or 0.0)
    rows = db.query(Expense.category, func.coalesce(func.sum(Expense.amount), 0.0)).filter(Expense.user_id == user_id).group_by(Expense.category).all()
    breakdown: Dict[CategoryEnum, float] = {c: 0.0 for c in CategoryEnum}
    for cat, s in rows:
        breakdown[cat] = float(s)
    return {
        "total_expense": float(total_expense or 0.0),
        "total_salary": total_salary,
        "remaining_amount": remaining,
        "category_breakdown": breakdown,
    }

@app.get("/")
def root():
    return {"message": "Expense & Budget API. See /docs for interactive docs."}

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("expense_budget_app:app", host="127.0.0.1", port=8000, reload=True)
