// UART with an 8-byte FIFO in each direction and a valid/ready byte interface.
// clks_per_bit sets the baud rate (clock / clks_per_bit); keep it at 8 or more and stable while bytes move.
// rx_overrun and rx_frame_error stay 1 until clear_errors. When the receive FIFO is full, new bytes are dropped.
`default_nettype none
module uart_fifo (
    input  wire        clk,
    input  wire        rst_n,
    input  wire [11:0] clks_per_bit,
    input  wire [7:0]  tx_data,
    input  wire        tx_valid,
    output wire        tx_ready,
    output wire        txd,
    input  wire        rxd,
    output wire [7:0]  rx_data,
    output wire        rx_valid,
    input  wire        rx_ready,
    output reg         rx_overrun,
    output reg         rx_frame_error,
    input  wire        clear_errors
);
    wire [7:0] tx_byte, rx_byte;
    wire tx_empty, tx_full, tx_take, rx_done, rx_bad, rx_empty, rx_full;

    sync_fifo #(.WIDTH(8), .ADDR(3)) tx_fifo (.clk(clk), .rst_n(rst_n), .push(tx_valid), .din(tx_data),
        .pop(tx_take), .dout(tx_byte), .empty(tx_empty), .full(tx_full));
    uart_tx tx (.clk(clk), .rst_n(rst_n), .clks_per_bit(clks_per_bit), .data(tx_byte), .valid(!tx_empty),
        .ready(tx_take), .txd(txd));
    uart_rx rx (.clk(clk), .rst_n(rst_n), .clks_per_bit(clks_per_bit), .rxd(rxd), .data(rx_byte),
        .valid(rx_done), .frame_error(rx_bad));
    sync_fifo #(.WIDTH(8), .ADDR(3)) rx_fifo (.clk(clk), .rst_n(rst_n), .push(rx_done), .din(rx_byte),
        .pop(rx_ready), .dout(rx_data), .empty(rx_empty), .full(rx_full));

    assign tx_ready = !tx_full;
    assign rx_valid = !rx_empty;
    always @(posedge clk) begin
        if (!rst_n) begin
            rx_overrun <= 1'b0; rx_frame_error <= 1'b0;
        end else begin                        // an error in the same clock as clear_errors is kept
            rx_overrun     <= (rx_done && rx_full) || (rx_overrun && !clear_errors);
            rx_frame_error <= rx_bad || (rx_frame_error && !clear_errors);
        end
    end
endmodule
`default_nettype wire
