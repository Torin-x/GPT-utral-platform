from vendor.turb_gpt_free_register.core.kakao_extract import (
    stripe_confirm_display_fields,
    stripe_js_checksum,
    stripe_rv_timestamp,
)


def test_stripe_js_checksum_matches_custom_checkout_bundle():
    assert stripe_js_checksum("pm_test") == "qto~d^n0=QU>azbyQroyPypN`w"


def test_stripe_rv_timestamp_matches_custom_checkout_bundle():
    assert stripe_rv_timestamp() == (
        "qto>n<Q=U&CyY&`>X^r<YNr<YN`<Y_C<Y_C<Y^`zY_`<Y^n{U>o&U&CyX=n#Yud=X=d&Xu\\;"
        "d_`Cd&L;YRn=Y=\\%YbL>XRL#exLCdOUue&T<[^n{U>e&U&Cyd_eyX=P>d&d&d=esd=YvY=nDYun$eO;&"
        "eu`CYb\\=d_n$YOQvXO;%XbX>XO\\DYO\\#X=\\;eRP>Y&P$[_\\%eu]uY%o?U^`w"
    )


def test_stripe_confirm_display_fields_only_include_present_shapes():
    assert stripe_confirm_display_fields({"total_summary": {"due": 0}}, "0") == {}
    fields = stripe_confirm_display_fields(
        {
            "line_item_group": {"id": "lig_test"},
            "total_summary": {"subtotal": 0, "tax_exclusive": 0, "tax_inclusive": 0},
        },
        "0",
    )
    assert fields["last_displayed_line_item_group_details"] == {
        "subtotal": 0,
        "total_exclusive_tax": 0,
        "total_inclusive_tax": 0,
        "total_discount_amount": 0,
        "shipping_rate_amount": 0,
    }
