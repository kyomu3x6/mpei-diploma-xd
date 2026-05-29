"""Reply keyboard markups."""

from aiogram.types import ReplyKeyboardMarkup, KeyboardButton
from aiogram.utils.keyboard import ReplyKeyboardBuilder

from bot.services.infra.locale_loader import get_button_text


def get_main_keyboard() -> ReplyKeyboardMarkup:
    """Get main menu keyboard."""
    builder = ReplyKeyboardBuilder()

    # Add buttons
    # builder.add(
    #     KeyboardButton(text="/tasks"),
    #     KeyboardButton(text="/help"),
    # )

    # Adjust buttons layout (2 buttons per row)
    builder.adjust(2)

    return builder.as_markup(
        resize_keyboard=True,
        is_persistent=True,
        input_field_placeholder="Choose an option...",
    )


def get_contact_keyboard() -> ReplyKeyboardMarkup:
    """Get contact sharing keyboard."""
    builder = ReplyKeyboardBuilder()

    builder.add(
        KeyboardButton(
            text=get_button_text(
                "reply_main_menu.contact_share",
                default="📱 Share Contact",
            ),
            request_contact=True,
        )
    )
    builder.row(
        KeyboardButton(
            text=get_button_text("reply_main_menu.back", default="🔙 Back"),
        )
    )

    return builder.as_markup(
        resize_keyboard=True,
        one_time_keyboard=True
    )


def get_location_keyboard() -> ReplyKeyboardMarkup:
    """Get location sharing keyboard."""
    builder = ReplyKeyboardBuilder()

    builder.add(
        KeyboardButton(
            text=get_button_text(
                "reply_main_menu.location_share",
                default="📍 Share Location",
            ),
            request_location=True,
        )
    )
    builder.row(
        KeyboardButton(
            text=get_button_text("reply_main_menu.back", default="🔙 Back"),
        )
    )

    return builder.as_markup(
        resize_keyboard=True,
        one_time_keyboard=True
    )


def get_yes_no_keyboard() -> ReplyKeyboardMarkup:
    """Get yes/no keyboard."""
    builder = ReplyKeyboardBuilder()

    builder.row(
        KeyboardButton(
            text=get_button_text("reply_main_menu.yes", default="✅ Yes"),
        ),
        KeyboardButton(
            text=get_button_text("reply_main_menu.no", default="❌ No"),
        ),
    )

    return builder.as_markup(
        resize_keyboard=True,
        one_time_keyboard=True
    )


def get_cancel_keyboard() -> ReplyKeyboardMarkup:
    """Get cancel keyboard."""
    builder = ReplyKeyboardBuilder()

    builder.add(
        KeyboardButton(
            text=get_button_text("reply_main_menu.cancel", default="❌ Cancel"),
        )
    )

    return builder.as_markup(
        resize_keyboard=True
    )


def get_back_keyboard() -> ReplyKeyboardMarkup:
    """Get back button keyboard."""
    builder = ReplyKeyboardBuilder()

    builder.add(
        KeyboardButton(
            text=get_button_text("reply_main_menu.back", default="🔙 Back"),
        )
    )

    return builder.as_markup(
        resize_keyboard=True
    )


def create_pagination_keyboard(
    current_page: int,
    total_pages: int,
    has_back: bool = True
) -> ReplyKeyboardMarkup:
    """
    Create pagination keyboard.
    
    Args:
        current_page: Current page number (1-based)
        total_pages: Total number of pages
        has_back: Whether to include back button
        
    Returns:
        Pagination keyboard markup
    """
    builder = ReplyKeyboardBuilder()

    # Navigation row
    nav_buttons = []

    if current_page > 1:
        nav_buttons.append(
            KeyboardButton(
                text=get_button_text(
                    "reply_main_menu.page_prev",
                    default="◀️ Previous",
                ),
            )
        )

    page_indicator_template = get_button_text(
        "reply_main_menu.page_indicator",
        default="📄 {current_page}/{total_pages}",
    )
    nav_buttons.append(
        KeyboardButton(
            text=page_indicator_template.format(
                current_page=current_page,
                total_pages=total_pages,
            ),
        )
    )

    if current_page < total_pages:
        nav_buttons.append(
            KeyboardButton(
                text=get_button_text(
                    "reply_main_menu.page_next",
                    default="Next ▶️",
                ),
            )
        )

    builder.row(*nav_buttons)

    # Back button
    if has_back:
        builder.row(
            KeyboardButton(
                text=get_button_text("reply_main_menu.back", default="🔙 Back"),
            )
        )

    return builder.as_markup(resize_keyboard=True)


def create_custom_keyboard(
    buttons: list[list[str]],
    resize: bool = True,
    one_time: bool = False,
    placeholder: str = None
) -> ReplyKeyboardMarkup:
    """
    Create custom keyboard from button layout.
    
    Args:
        buttons: 2D list of button texts
        resize: Whether to resize keyboard
        one_time: Whether to hide after use
        placeholder: Input field placeholder
        
    Returns:
        Custom keyboard markup
    """
    builder = ReplyKeyboardBuilder()
    
    for row in buttons:
        builder.row(*[KeyboardButton(text=text) for text in row])
    
    return builder.as_markup(
        resize_keyboard=resize,
        one_time_keyboard=one_time,
        input_field_placeholder=placeholder
    )
