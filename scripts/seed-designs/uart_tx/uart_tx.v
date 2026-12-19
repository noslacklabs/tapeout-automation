module uart_tx (
    input  wire       clk,
    input  wire       rst_n,
    input  wire       start,
    input  wire [7:0] data,
    output reg        tx,
    output reg        busy
);
    reg [1:0] tick;
    reg [3:0] bitn;
    reg [8:0] shift;
    always @(posedge clk) begin
        if (!rst_n) begin
            tx <= 1'b1; busy <= 1'b0; tick <= 2'd0; bitn <= 4'd0; shift <= 9'h1ff;
        end else if (!busy) begin
            if (start) begin
                busy <= 1'b1; tx <= 1'b0; shift <= {1'b1, data}; tick <= 2'd0; bitn <= 4'd0;
            end
        end else begin
            tick <= tick + 2'd1;
            if (tick == 2'd3) begin
                if (bitn == 4'd9) begin
                    busy <= 1'b0; tx <= 1'b1;
                end else begin
                    tx <= shift[0]; shift <= {1'b1, shift[8:1]}; bitn <= bitn + 4'd1;
                end
            end
        end
    end
endmodule
