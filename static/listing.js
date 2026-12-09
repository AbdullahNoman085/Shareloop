// Review lead: Unknown. Browser behaviour used by the HTML forms.

// Keep fields relevant to the selected listing type.
// The server checks the same rules even when JavaScript is unavailable.
const listingType = document.getElementById("listing_type");
const lendingFields = document.getElementById("lending-fields");
const lendingConditions = document.getElementById("lending_conditions");
const price = document.getElementById("price");
const priceFields = document.getElementById("price-fields");

function updateListingFields() {
    const isLoan = listingType.value === "loan";
    lendingFields.hidden = !isLoan;
    lendingConditions.disabled = !isLoan;
    price.required = listingType.value === "sale";
    price.disabled = isLoan;
    priceFields.hidden = isLoan;
}

listingType.addEventListener("change", updateListingFields);
updateListingFields();
