from aiogram.fsm.state import StatesGroup, State

class Onboarding(StatesGroup):
    expense_categories = State()
    income_categories = State()


class AutoPay(StatesGroup):
    new_category = State()
