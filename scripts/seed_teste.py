"""Dataset FICTICIO para o ambiente docker de auditoria.

Uso: docker compose run --rm migrate python -m scripts.seed_teste
Idempotente: se o usuario 'superadmin' ja existir, nao recria.

Cria:
  superadmin        -> Super Admin da plataforma (is_super_admin)
  admin.conta       -> AccountRole.admin, mas SEM is_super_admin
  membro.a          -> membro com Area A (escrita) e Area B (somente leitura)
  Area A / Area B   -> duas areas financeiras
  Conta A / Conta B -> contas, cada uma em sua area
  Cartao A          -> cartao financiado pela Conta A
  despesas de cartao na Area A e na Area B (Area B so leitura para membro.a)
  abastecimento avulso (sem transacao) no workspace
"""
from datetime import date
from decimal import Decimal

from sqlalchemy import select

from app.database import SessionLocal
from app.models import (
    Account, AccountRole, AccountType, AreaAccessLevel, Card, Category, FuelFillup, MemberRole,
    Person, PersonType, SystemAccount, Transaction, TransactionStatus, TransactionType, User,
    UserPersonAccess, Vehicle, Workspace, WorkspaceMember,
)
from app.security import hash_password
from scripts.seed import seed_categories

SENHA = "teste-auditoria-2026"

USUARIOS = {
    "superadmin": ("Super Admin", AccountRole.admin, True),
    "admin.conta": ("Admin da Conta", AccountRole.admin, False),
    "membro.a": ("Membro A", AccountRole.member, False),
}


def _usuario(db, conta, workspace, username, full_name, role, is_super):
    user = db.scalar(select(User).where(User.username == username))
    if user:
        return user
    user = User(
        system_account_id=conta.id, username=username, full_name=full_name,
        password_hash=hash_password(SENHA), account_role=role, is_super_admin=is_super,
    )
    db.add(user)
    db.flush()
    db.add(WorkspaceMember(workspace_id=workspace.id, user_id=user.id, role=MemberRole.admin))
    return user


def run():
    with SessionLocal() as db:
        if db.scalar(select(User.id).where(User.username == "superadmin")):
            print("Seed de teste ja aplicado; nada a fazer.")
            return

        conta = SystemAccount(name="Conta Auditoria", is_super_account=True)
        db.add(conta)
        db.flush()
        workspace = Workspace(system_account_id=conta.id, name="Workspace Auditoria")
        db.add(workspace)
        db.flush()
        seed_categories(db, workspace.id)

        _usuario(db, conta, workspace, "superadmin", *USUARIOS["superadmin"])
        _usuario(db, conta, workspace, "admin.conta", *USUARIOS["admin.conta"])
        membro = _usuario(db, conta, workspace, "membro.a", *USUARIOS["membro.a"])

        area_a = Person(workspace_id=workspace.id, name="Area A", person_type=PersonType.personal)
        area_b = Person(workspace_id=workspace.id, name="Area B", person_type=PersonType.personal)
        db.add_all([area_a, area_b])
        db.flush()
        db.add_all([
            UserPersonAccess(user_id=membro.id, person_id=area_a.id, access_level=AreaAccessLevel.write),
            UserPersonAccess(user_id=membro.id, person_id=area_b.id, access_level=AreaAccessLevel.read),
        ])
        membro.default_person_id = area_a.id

        conta_a = Account(workspace_id=workspace.id, person_id=area_a.id, name="Conta A",
                          account_type=AccountType.checking, initial_balance=Decimal("1000.00"))
        conta_b = Account(workspace_id=workspace.id, person_id=area_b.id, name="Conta B",
                          account_type=AccountType.checking, initial_balance=Decimal("500.00"))
        db.add_all([conta_a, conta_b])
        db.flush()

        categoria = db.scalar(select(Category).where(
            Category.workspace_id == workspace.id, Category.kind == TransactionType.expense,
        ))
        cartao_a = Card(workspace_id=workspace.id, account_id=conta_a.id, name="Cartao A",
                        brand="Teste", credit_limit=Decimal("5000.00"), closing_day=5, due_day=10)
        db.add(cartao_a)
        db.flush()

        hoje = date.today()
        db.add_all([
            Transaction(workspace_id=workspace.id, transaction_type=TransactionType.expense,
                        description="Compra cartao - Area A", amount=Decimal("100.00"),
                        transaction_date=hoje, status=TransactionStatus.paid,
                        account_id=conta_a.id, card_id=cartao_a.id, person_id=area_a.id,
                        category_id=categoria.id if categoria else None, payment_method="Débito",
                        created_by_id=membro.id, competence_year=hoje.year, competence_month=hoje.month),
            Transaction(workspace_id=workspace.id, transaction_type=TransactionType.expense,
                        description="Compra cartao - Area B (somente leitura)", amount=Decimal("250.00"),
                        transaction_date=hoje, status=TransactionStatus.paid,
                        account_id=conta_a.id, card_id=cartao_a.id, person_id=area_b.id,
                        category_id=categoria.id if categoria else None, payment_method="Débito",
                        created_by_id=membro.id, competence_year=hoje.year, competence_month=hoje.month),
        ])

        veiculo_a = Vehicle(workspace_id=workspace.id, name="Veiculo Area A", initial_odometer_km=Decimal("1000"))
        veiculo_b = Vehicle(workspace_id=workspace.id, name="Veiculo Area B", initial_odometer_km=Decimal("2000"))
        db.add_all([veiculo_a, veiculo_b])
        db.flush()
        db.add(FuelFillup(workspace_id=workspace.id, vehicle_id=veiculo_b.id, transaction_id=None,
                          fillup_date=hoje, odometer_km=Decimal("2100"), liters=Decimal("40"),
                          price_per_liter=Decimal("5.00"), is_full_tank=True, station="Posto Area B"))

        db.commit()
        print("Seed de teste aplicado.")
        for nome in USUARIOS:
            print(f"  usuario: {nome}  senha: {SENHA}")


if __name__ == "__main__":
    run()
